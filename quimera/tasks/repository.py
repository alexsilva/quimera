"""Repositório de tasks/jobs com ``db_path`` fixo por instância."""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone

from ..domain.task_states import TaskStatus, TaskType, can_transition
from ..runtime.models import JobRecord, TaskRecord
from ..app.event_sink import EventSink
from ..workflows.schema import (
    EXEC_CLAIM_GATE_SQL,
    REVIEW_CLAIM_GATE_SQL,
    ensure_workflow_schema,
)
from .events import (
    TaskEvent,
    TaskProposed,
    TaskApproved,
    TaskRejected,
    TaskStarted,
    TaskSubmittedForReview,
    TaskReviewStarted,
    TaskCompleted,
    TaskFailed,
    TaskRequeued,
)

_logger = logging.getLogger(__name__)

_UNSET = object()


def _inserted_row_id(cur: sqlite3.Cursor) -> int:
    """Id da linha recém-inserida; ``lastrowid`` só é None antes de um INSERT."""
    row_id = cur.lastrowid
    if row_id is None:
        raise RuntimeError("INSERT não devolveu rowid")
    return int(row_id)


class TaskRepository:
    """Repositório de persistência para CRUD de tasks/jobs (SQLite)."""

    def __init__(self, db_path: str, event_sink: EventSink | None = None):
        if not db_path:
            raise ValueError("db_path is required")
        self.db_path = db_path
        self.event_sink = event_sink
        self._init_db()

    # ── Infra privada ─────────────────────────────────────────────────

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, check_same_thread=False)
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA journal_mode=WAL;")
        return conn

    def _publish(self, event: TaskEvent) -> None:
        if self.event_sink is not None:
            try:
                self.event_sink.publish(event)
            except Exception as exc:
                _logger.warning("publicar %s falhou: %s", type(event).__name__, exc, exc_info=True)

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    def timestamp(self) -> str:
        """Timestamp UTC no mesmo formato das colunas de data do banco."""
        return self._now()

    @staticmethod
    def _stale_attempt(current: int | None, expected: int | None) -> bool:
        """True quando uma tentativa antiga tenta escrever sobre uma mais nova."""
        return expected is not None and int(current or 0) != int(expected)

    def _publish_requeue(
        self,
        task_id: int,
        job_id: int,
        reason: str | None,
        failed_agent: str,
        attempt: int,
        exhausted: bool,
        assigned_to: str | None = None,
    ) -> None:
        if exhausted:
            self._publish(
                TaskFailed(task_id=task_id, job_id=job_id, reason=reason, failed_agent=failed_agent)
            )
            return
        self._publish(
            TaskRequeued(
                task_id=task_id,
                job_id=job_id,
                reason=reason,
                failed_agent=failed_agent,
                attempt=attempt,
                assigned_to=assigned_to,
            )
        )

    @staticmethod
    def _failed_agents_token(agent_name: str) -> str:
        return f"|{agent_name}|"

    def _init_db(self) -> None:
        conn = self._conn()
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS jobs (
                id          INTEGER PRIMARY KEY,
                description TEXT NOT NULL,
                status      TEXT NOT NULL,
                created_by  TEXT,
                created_at  DATETIME,
                updated_at  DATETIME,
                started_at  DATETIME,
                completed_at DATETIME
            );
        """)
        cur.execute("PRAGMA table_info(jobs)")
        existing_jobs = {row[1] for row in cur.fetchall()}
        job_migrations = {
            "started_at": "DATETIME",
            "completed_at": "DATETIME",
        }
        for col, spec in job_migrations.items():
            if col not in existing_jobs:
                cur.execute(f"ALTER TABLE jobs ADD COLUMN {col} {spec}")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS tasks (
                id             INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id         INTEGER NOT NULL,
                description    TEXT    NOT NULL,
                body           TEXT,
                status         TEXT    NOT NULL,
                task_type      TEXT    NOT NULL DEFAULT 'general',
                origin         TEXT    NOT NULL DEFAULT 'legacy',
                assigned_to    TEXT,
                result         TEXT,
                notes          TEXT,
                priority       TEXT,
                created_at     DATETIME,
                updated_at     DATETIME,
                started_at     DATETIME,
                completed_at   DATETIME,
                created_by     TEXT,
                approved_by    TEXT,
                source_context TEXT,
                FOREIGN KEY (job_id) REFERENCES jobs (id) ON DELETE CASCADE
            );
        """)
        cur.execute("PRAGMA table_info(tasks)")
        existing = {row[1] for row in cur.fetchall()}
        migrations = {
            "task_type": "TEXT NOT NULL DEFAULT 'general'",
            "origin": "TEXT NOT NULL DEFAULT 'legacy'",
            "requested_by": "TEXT",
            "reviewed_by": "TEXT",
            "attempt_count": "INTEGER NOT NULL DEFAULT 0",
            "rework_count": "INTEGER NOT NULL DEFAULT 0",
            "failed_agents": "TEXT",
            "failed_reviewers": "TEXT",
            "started_at": "DATETIME",
            "completed_at": "DATETIME",
        }
        for col, spec in migrations.items():
            if col not in existing:
                cur.execute(f"ALTER TABLE tasks ADD COLUMN {col} {spec}")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS task_dependencies (
                task_id INTEGER NOT NULL,
                depends_on_task_id INTEGER NOT NULL,
                created_at DATETIME NOT NULL,
                PRIMARY KEY(task_id, depends_on_task_id),
                CHECK(task_id != depends_on_task_id),
                FOREIGN KEY(task_id) REFERENCES tasks(id) ON DELETE CASCADE,
                FOREIGN KEY(depends_on_task_id) REFERENCES tasks(id) ON DELETE CASCADE
            );
        """)
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_task_dependencies_parent "
            "ON task_dependencies(depends_on_task_id)"
        )
        cur.execute("""CREATE TABLE IF NOT EXISTS delegation_steps (
            task_id INTEGER NOT NULL, step_index INTEGER NOT NULL,
            requested_agent TEXT NOT NULL, executed_by TEXT NOT NULL,
            task_type TEXT NOT NULL, result TEXT, created_at DATETIME NOT NULL,
            PRIMARY KEY(task_id, step_index),
            FOREIGN KEY(task_id) REFERENCES tasks(id) ON DELETE CASCADE)""")
        cur.execute("""CREATE TABLE IF NOT EXISTS agent_ratings (
            task_id INTEGER NOT NULL, step_index INTEGER NOT NULL,
            evaluator TEXT NOT NULL, executor TEXT NOT NULL, task_type TEXT NOT NULL,
            contribution TEXT NOT NULL DEFAULT 'execution',
            rating INTEGER NOT NULL CHECK(rating BETWEEN 1 AND 5),
            created_at DATETIME NOT NULL, updated_at DATETIME NOT NULL,
            PRIMARY KEY(task_id, step_index, contribution),
            FOREIGN KEY(task_id, step_index)
                REFERENCES delegation_steps(task_id, step_index) ON DELETE CASCADE)""")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_agent_ratings_executor_type "
                    "ON agent_ratings(executor, task_type, contribution)")
        ensure_workflow_schema(conn)
        conn.commit()
        conn.close()

    def record_delegation_steps(self, task_id: int, steps: list[dict]) -> None:
        """Persiste o executor efetivo de cada etapa bem-sucedida."""
        now = self._now()
        with self.transaction() as conn:
            task = conn.execute("SELECT task_type FROM tasks WHERE id=?", (task_id,)).fetchone()
            if task is None:
                raise ValueError(f"task {task_id} não existe")
            for step in steps:
                conn.execute("""INSERT INTO delegation_steps
                    (task_id, step_index, requested_agent, executed_by, task_type, result, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(task_id, step_index) DO UPDATE SET
                    requested_agent=excluded.requested_agent, executed_by=excluded.executed_by,
                    task_type=excluded.task_type, result=excluded.result""",
                    (task_id, int(step["step_index"]), str(step["requested_agent"]),
                     str(step["executed_by"]),
                     str(getattr(step.get("task_type"), "value", step.get("task_type") or task[0])),
                     step.get("result"), now))

    def rate_delegation_step(self, task_id: int, step_index: int, evaluator: str, rating: int) -> dict:
        """Registra/corrige a avaliação do delegador para uma etapa."""
        if isinstance(rating, bool) or not isinstance(rating, int) or not 1 <= rating <= 5:
            raise ValueError("rating deve ser um inteiro entre 1 e 5")
        now = self._now()
        with self.transaction() as conn:
            task = conn.execute("SELECT status, requested_by FROM tasks WHERE id=?", (task_id,)).fetchone()
            if task is None:
                raise ValueError(f"task {task_id} não existe")
            if task[0] != TaskStatus.COMPLETED:
                raise ValueError("somente delegações concluídas podem ser avaliadas")
            if not task[1] or task[1] != evaluator:
                raise PermissionError("somente o agente que delegou pode avaliar esta task")
            step = conn.execute("SELECT executed_by, task_type FROM delegation_steps WHERE task_id=? AND step_index=?",
                                (task_id, step_index)).fetchone()
            if step is None:
                raise ValueError("etapa não encontrada ou sem execução bem-sucedida")
            conn.execute("""INSERT INTO agent_ratings
                (task_id, step_index, evaluator, executor, task_type, contribution, rating, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, 'execution', ?, ?, ?)
                ON CONFLICT(task_id, step_index, contribution) DO UPDATE SET
                evaluator=excluded.evaluator, executor=excluded.executor, task_type=excluded.task_type,
                rating=excluded.rating, updated_at=excluded.updated_at""",
                (task_id, step_index, evaluator, step[0], step[1], rating, now, now))
        return {"task_id": task_id, "step_index": step_index, "executor": step[0],
                "task_type": step[1], "rating": rating, "evaluator": evaluator}

    def get_agent_ratings(self, executor: str) -> dict:
        """Agrega avaliações gerais e por tipo de tarefa para um executor."""
        conn = self._conn()
        try:
            overall = conn.execute("""SELECT AVG(rating), COUNT(*)
                FROM agent_ratings WHERE executor=?""", (executor,)).fetchone()
            rows = conn.execute("""SELECT task_type, AVG(rating), COUNT(*)
                FROM agent_ratings WHERE executor=? GROUP BY task_type
                ORDER BY task_type""", (executor,)).fetchall()
        finally:
            conn.close()
        if not overall or not overall[1]:
            return {}
        result = {
            "overall": {
                "average": round(float(overall[0]), 2),
                "count": int(overall[1]),
            }
        }
        for row in rows:
            result[row[0]] = {
                "average": round(float(row[1]), 2),
                "count": int(row[2]),
            }
        return result

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Transação ``BEGIN IMMEDIATE`` para operações compostas e atômicas."""
        conn = self._conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    # ── Jobs ──────────────────────────────────────────────────────────

    def add_job(
        self, description: str, created_by: str | None = None, job_id: int | None = None
    ) -> int:
        """Cria um job (ou reutiliza ``job_id`` existente)."""
        conn = self._conn()
        cur = conn.cursor()
        now = self._now()
        try:
            cur.execute("BEGIN IMMEDIATE")
            if job_id is not None:
                cur.execute("SELECT id FROM jobs WHERE id = ?", (job_id,))
                if cur.fetchone():
                    conn.close()
                    return job_id
                cur.execute(
                    "INSERT INTO jobs(id, description, status, created_by, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (job_id, description, "planning", created_by, now, now),
                )
            else:
                cur.execute(
                    "INSERT INTO jobs(description, status, created_by, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                    (description, "planning", created_by, now, now),
                )
                job_id = _inserted_row_id(cur)
            conn.commit()
            conn.close()
            return int(job_id)
        except Exception:
            conn.rollback()
            conn.close()
            raise

    def list_jobs(self, filt: dict | None = None) -> list[JobRecord]:
        """Lista jobs com filtros opcionais."""
        filt = filt or {}
        conn = self._conn()
        cur = conn.cursor()
        sql = (
            "SELECT id, description, status, created_by, created_at, updated_at, "
            "started_at, completed_at FROM jobs"
        )
        clauses: list[str] = []
        params: list = []
        if "status" in filt:
            clauses.append("status = ?")
            params.append(filt["status"])
        if "created_by" in filt:
            clauses.append("created_by = ?")
            params.append(filt["created_by"])
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY updated_at ASC, id ASC"
        cur.execute(sql, tuple(params))
        rows = cur.fetchall()
        conn.close()
        return [
            JobRecord(
                id=r[0],
                description=r[1],
                status=r[2],
                created_by=r[3],
                created_at=r[4],
                updated_at=r[5],
                started_at=r[6],
                completed_at=r[7],
            )
            for r in rows
        ]

    def get_job(self, job_id: int) -> JobRecord | None:
        """Retorna um job por ID."""
        conn = self._conn()
        cur = conn.cursor()
        cur.execute(
            "SELECT id, description, status, created_by, created_at, updated_at, "
            "started_at, completed_at FROM jobs WHERE id = ?",
            (job_id,),
        )
        row = cur.fetchone()
        conn.close()
        if not row:
            return None
        return JobRecord(
            id=row[0],
            description=row[1],
            status=row[2],
            created_by=row[3],
            created_at=row[4],
            updated_at=row[5],
            started_at=row[6],
            completed_at=row[7],
        )

    def update_job_status(self, job_id: int, status: str) -> bool:
        """Atualiza o status de um job."""
        conn = self._conn()
        cur = conn.cursor()
        now = self._now()
        status_text = str(getattr(status, "value", status))
        started_at_sql = ""
        completed_at_sql = ""
        params: list = [status_text, now]
        if status_text in {"active", "in_progress", "completed", "failed", "rejected", "cancelled"}:
            started_at_sql = ", started_at = COALESCE(started_at, ?)"
            params.append(now)
        if status_text in {"completed", "failed", "rejected", "cancelled"}:
            completed_at_sql = ", completed_at = COALESCE(completed_at, ?)"
            params.append(now)
        params.append(job_id)
        try:
            cur.execute("BEGIN IMMEDIATE")
            cur.execute(
                f"UPDATE jobs SET status = ?, updated_at = ?{started_at_sql}{completed_at_sql} WHERE id = ?",
                tuple(params),
            )
            conn.commit()
            affected = cur.rowcount
            conn.close()
            return affected > 0
        except Exception:
            conn.rollback()
            conn.close()
            raise

    # ── Tasks — leitura ───────────────────────────────────────────────

    def list_tasks(self, filt: dict | None = None) -> list[TaskRecord]:
        """Lista tasks com filtros opcionais."""
        filt = filt or {}
        conn = self._conn()
        cur = conn.cursor()
        sql = (
            "SELECT id, job_id, description, body, status, task_type, origin, assigned_to, "
            "result, notes, priority, created_at, updated_at, created_by, requested_by, "
            "started_at, completed_at, reviewed_by, attempt_count, rework_count "
            "FROM tasks"
        )
        clauses: list[str] = []
        params: list = []
        for col in ("job_id", "status", "assigned_to", "task_type", "origin", "id"):
            if col in filt:
                clauses.append(f"{col} = ?")
                params.append(filt[col])
        if "ids" in filt:
            ids = [int(value) for value in filt["ids"]]
            clauses.append(f"id IN ({', '.join('?' for _ in ids)})")
            params.extend(ids)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY id ASC"
        cur.execute(sql, tuple(params))
        rows = cur.fetchall()
        conn.close()
        return [
            TaskRecord(
                id=r[0],
                job_id=r[1],
                description=r[2],
                body=r[3],
                status=r[4],
                task_type=r[5],
                origin=r[6],
                assigned_to=r[7],
                result=r[8],
                notes=r[9],
                priority=r[10],
                created_at=r[11],
                updated_at=r[12],
                created_by=r[13],
                requested_by=r[14],
                started_at=r[15],
                completed_at=r[16],
                reviewed_by=r[17],
                attempt_count=int(r[18] or 0),
                rework_count=int(r[19] or 0),
            )
            for r in rows
        ]

    def find_task_by_source_context(self, source_context: str) -> TaskRecord | None:
        """Finds one task by its stable external source identity."""
        if not str(source_context or "").strip():
            return None
        conn = self._conn()
        cur = conn.cursor()
        cur.execute(
            "SELECT id FROM tasks WHERE source_context = ? ORDER BY id ASC LIMIT 1",
            (str(source_context),),
        )
        row = cur.fetchone()
        conn.close()
        if not row:
            return None
        tasks = self.list_tasks({"id": int(row[0])})
        return tasks[0] if tasks else None

    def add_task_dependency(self, task_id: int, depends_on_task_id: int) -> bool:
        """Adds an idempotent prerequisite edge between two tasks."""
        with self.transaction() as conn:
            return self.insert_task_dependency(conn, task_id, depends_on_task_id)

    def insert_task_dependency(
        self, conn: sqlite3.Connection, task_id: int, depends_on_task_id: int
    ) -> bool:
        """Insere a aresta (idempotente, sem ciclos) dentro de uma transação do chamador."""
        if int(task_id) == int(depends_on_task_id):
            raise ValueError("task nao pode depender de si mesma")
        creates_cycle = conn.execute(
            """
            WITH RECURSIVE reachable(task_id) AS (
                SELECT ?
                UNION
                SELECT edge.depends_on_task_id
                FROM task_dependencies AS edge
                JOIN reachable ON edge.task_id = reachable.task_id
            )
            SELECT 1 FROM reachable WHERE task_id = ? LIMIT 1
            """,
            (int(depends_on_task_id), int(task_id)),
        ).fetchone()
        if creates_cycle:
            raise ValueError("dependencia criaria ciclo entre tasks")
        cur = conn.execute(
            "INSERT OR IGNORE INTO task_dependencies(task_id, depends_on_task_id, created_at) "
            "VALUES (?, ?, ?)",
            (int(task_id), int(depends_on_task_id), self._now()),
        )
        return cur.rowcount > 0

    def list_task_dependencies(self, task_id: int) -> list[int]:
        """Returns direct prerequisite task IDs in stable order."""
        conn = self._conn()
        rows = conn.execute(
            "SELECT depends_on_task_id FROM task_dependencies "
            "WHERE task_id = ? ORDER BY depends_on_task_id ASC",
            (int(task_id),),
        ).fetchall()
        conn.close()
        return [int(row[0]) for row in rows]

    # ── Tasks — escrita ───────────────────────────────────────────────

    def transition_tasks(
        self,
        conn: sqlite3.Connection,
        task_ids: list[int],
        to_status: TaskStatus,
        *,
        reason: str | None = None,
    ) -> list[int]:
        """Transiciona em lote, na transação do chamador, as tasks que podem ir a ``to_status``.

        Devolve os ids efetivamente alterados; tasks em estado que não admite a
        transição (ex.: já concluídas) ficam intactas.
        """
        changed: list[int] = []
        now = self._now()
        for task_id in task_ids:
            row = conn.execute(
                "SELECT status FROM tasks WHERE id = ?", (int(task_id),)
            ).fetchone()
            if not row or not can_transition(row[0], to_status):
                continue
            conn.execute(
                "UPDATE tasks SET status = ?, notes = ?, completed_at = ?, updated_at = ? "
                "WHERE id = ?",
                (to_status, reason, now, now, int(task_id)),
            )
            changed.append(int(task_id))
        return changed

    def requeue_interrupted(
        self,
        conn: sqlite3.Connection,
        task_id: int,
        reason: str,
        *,
        observed: tuple[str, int, str | None] | None = None,
    ) -> bool:
        """Recoloca na fila uma task cuja execução ou revisão foi interrompida.

        Execução interrompida (reinício, lease expirado) volta a ``pending`` com
        nova tentativa e o mesmo dono: a interrupção não é falha do agente nem
        consome as entregas da task. Revisão interrompida volta a
        ``pending_review`` e preserva o resultado do executor. ``observed`` =
        ``(status, attempt_count, updated_at)`` lidos na decisão: se a linha mudou
        desde então (novo claim ou desfecho), nada é alterado.
        """
        row = conn.execute(
            "SELECT status, attempt_count, updated_at FROM tasks WHERE id = ?", (int(task_id),)
        ).fetchone()
        if not row:
            return False
        if observed is not None and (row[0], int(row[1] or 0), row[2]) != observed:
            return False
        now = self._now()
        if row[0] == TaskStatus.REVIEWING:
            conn.execute(
                "UPDATE tasks SET status = ?, reviewed_by = NULL, notes = ?, updated_at = ? "
                "WHERE id = ?",
                (TaskStatus.PENDING_REVIEW, reason, now, int(task_id)),
            )
            return True
        if row[0] != TaskStatus.IN_PROGRESS:
            return False
        conn.execute(
            "UPDATE tasks SET status = ?, result = NULL, notes = ?, attempt_count = ?, "
            "started_at = NULL, completed_at = NULL, updated_at = ? WHERE id = ?",
            (TaskStatus.PENDING, reason, int(row[1] or 0) + 1, now, int(task_id)),
        )
        return True

    def unassign_pending_task(self, task_id: int, owner: str) -> bool:
        """Solta uma task ainda ``pending`` de ``owner`` para que outro agente a reivindique.

        CAS no dono: se a task mudou de mãos desde a leitura, nada é alterado.
        """
        with self.transaction() as conn:
            cur = conn.execute(
                "UPDATE tasks SET assigned_to = NULL, updated_at = ? "
                "WHERE id = ? AND status = ? AND assigned_to = ?",
                (self._now(), int(task_id), TaskStatus.PENDING, owner),
            )
            return cur.rowcount == 1

    def set_tasks_job(
        self, conn: sqlite3.Connection, task_ids: list[int], job_id: int
    ) -> None:
        """Move tasks para outro job (adoção de workflows de uma sessão anterior)."""
        for task_id in task_ids:
            conn.execute(
                "UPDATE tasks SET job_id = ?, updated_at = ? WHERE id = ?",
                (int(job_id), self._now(), int(task_id)),
            )

    def release_agent_tasks(self, agent_name: str) -> None:
        """Libera para reatribuição as tasks pendentes de um agente que ficou indisponível.

        Só as que esperam na fila: a run em curso, que a suspensão por falhas
        em outras chamadas não invalida, termina e segue o caminho normal; se
        ela fosse solta aqui, outro agente a reivindicaria e as duas runs
        escreveriam na mesma task. Tasks de rastreamento de delegação
        (origin='delegate') não são roteáveis: o desfecho delas é gravado pelo
        finalize do delegate com a causa real da falha. Tasks de workflow
        também ficam: a reconciliação do workflow solta a task pronta de dono
        indisponível e avisa no feed.
        """
        conn = self._conn()
        cur = conn.cursor()
        try:
            cur.execute("BEGIN IMMEDIATE")
            cur.execute(
                "UPDATE tasks SET assigned_to = NULL, updated_at = ? "
                "WHERE assigned_to = ? AND status = ? "
                "AND origin NOT IN ('delegate', 'workflow')",
                (self._now(), agent_name, TaskStatus.PENDING),
            )
            conn.commit()
            conn.close()
        except Exception:
            conn.rollback()
            conn.close()
            raise

    def create_task(
        self,
        job_id: int,
        description: str,
        *,
        task_type: TaskType | str = TaskType.GENERAL,
        assigned_to: str | None = None,
        origin: str = "human_command",
        status: TaskStatus | str = TaskStatus.PENDING,
        priority: str = "medium",
        created_by: str | None = None,
        requested_by: str | None = None,
        notes: str | None = None,
        body: str | None = None,
        source_context: str | None = None,
    ) -> int:
        """Cria uma task no job informado."""
        with self.transaction() as conn:
            task_id = self.insert_task(
                conn,
                job_id,
                description,
                task_type=task_type,
                assigned_to=assigned_to,
                origin=origin,
                status=status,
                priority=priority,
                created_by=created_by,
                requested_by=requested_by,
                notes=notes,
                body=body,
                source_context=source_context,
            )
        self._publish(
            TaskProposed(
                task_id=int(task_id),
                job_id=job_id,
                description=description,
                task_type=task_type,
                requested_by=requested_by,
                source_context=source_context,
            )
        )
        return task_id

    def insert_task(
        self,
        conn: sqlite3.Connection,
        job_id: int,
        description: str,
        *,
        task_type: TaskType | str = TaskType.GENERAL,
        assigned_to: str | None = None,
        origin: str = "human_command",
        status: TaskStatus | str = TaskStatus.PENDING,
        priority: str = "medium",
        created_by: str | None = None,
        requested_by: str | None = None,
        notes: str | None = None,
        body: str | None = None,
        source_context: str | None = None,
    ) -> int:
        """Insere a task dentro de uma transação do chamador e devolve o id."""
        now = self._now()
        started_at = now if str(status) == TaskStatus.IN_PROGRESS else None
        cur = conn.execute(
            """
            INSERT INTO tasks(job_id, description, body, status, task_type, origin, assigned_to,
                              priority, created_at, updated_at, started_at, created_by, requested_by, notes, source_context)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job_id,
                description,
                body,
                status,
                task_type,
                origin,
                assigned_to,
                priority,
                now,
                now,
                started_at,
                created_by,
                requested_by,
                notes,
                source_context,
            ),
        )
        return _inserted_row_id(cur)

    def update_task(
        self,
        task_id: int,
        status: TaskStatus | str,
        result: str | None = None,
        notes: str | None = None,
    ) -> bool:
        """Atualiza status/result/notes com timestamps refletindo o progresso."""
        conn = self._conn()
        cur = conn.cursor()
        try:
            cur.execute("BEGIN IMMEDIATE")
            now = self._now()
            status_str = status.value if isinstance(status, TaskStatus) else status
            started_at_sql = ""
            completed_at_sql = ""
            if status_str == TaskStatus.IN_PROGRESS.value:
                started_at_sql = ", started_at = COALESCE(started_at, ?)"
            elif status_str in (
                TaskStatus.COMPLETED.value,
                TaskStatus.FAILED.value,
                TaskStatus.REJECTED.value,
                TaskStatus.CANCELLED.value,
            ):
                completed_at_sql = ", completed_at = ?"
            params: list = [status, result, notes, now]
            if started_at_sql:
                params.append(now)
            if completed_at_sql:
                params.append(now)
            params.append(task_id)
            cur.execute(
                f"UPDATE tasks SET status = ?, result = ?, notes = ?, updated_at = ?{started_at_sql}{completed_at_sql} WHERE id = ?",
                params,
            )
            conn.commit()
            affected = cur.rowcount
            conn.close()
            return affected > 0
        except Exception:
            conn.rollback()
            conn.close()
            raise

    def fail_task(
        self,
        task_id: int,
        reason: str | None = None,
        *,
        expected_attempt: int | None = None,
        expected_status: TaskStatus | str | None = None,
    ) -> bool:
        """Marca task como failed."""
        return self.transition_task(
            task_id,
            TaskStatus.FAILED,
            result=reason,
            notes=reason,
            expected_attempt=expected_attempt,
            expected_status=expected_status,
        )

    def requeue_task(
        self,
        task_id: int,
        failed_agent: str,
        reason: str | None = None,
        *,
        expected_attempt: int | None = None,
        exclude_agent: bool = True,
    ) -> bool:
        """Retorna task para pending após falha de execução, para outro agente.

        ``failed_agent`` entra em ``failed_agents`` e não reivindica mais a task.
        ``exclude_agent=False`` é para o agente que ficou indisponível (rate
        limit, suspensão): a task vai para quem estiver disponível e ele pode
        retomá-la quando voltar.
        """
        conn = self._conn()
        cur = conn.cursor()
        try:
            cur.execute("BEGIN IMMEDIATE")
            now = self._now()
            cur.execute(
                "SELECT status, failed_agents, attempt_count, job_id FROM tasks WHERE id = ?",
                (task_id,),
            )
            row = cur.fetchone()
            if not row:
                conn.rollback()
                conn.close()
                return False
            if not can_transition(row[0], TaskStatus.PENDING) or self._stale_attempt(
                row[2], expected_attempt
            ):
                conn.rollback()
                conn.close()
                return False
            failed_agents = row[1] or ""
            token = self._failed_agents_token(failed_agent)
            if exclude_agent and token not in failed_agents:
                failed_agents += token
            attempt_count = int(row[2] or 0) + 1
            job_id = row[3]
            cur.execute(
                "UPDATE tasks SET status = ?, assigned_to = NULL, result = ?, notes = ?, "
                "failed_agents = ?, attempt_count = ?, started_at = NULL, completed_at = NULL, "
                "updated_at = ? WHERE id = ?",
                (TaskStatus.PENDING, reason, reason, failed_agents or None, attempt_count, now, task_id),
            )
            conn.commit()
            conn.close()
            self._publish_requeue(task_id, job_id, reason, failed_agent, attempt_count, False)
            return True
        except Exception:
            conn.rollback()
            conn.close()
            raise

    def complete_task(
        self,
        task_id: int,
        result: str | None = None,
        reviewed_by: str | None = None,
        *,
        notes: str | None = None,
        executed_by: str | None = None,
        expected_attempt: int | None = None,
    ) -> bool:
        """Conclui task respeitando state machine.

        ``notes`` permite persistir um recibo no sucesso (ex.: delegação que
        concluiu via fallback); omitido, preserva o comportamento de limpar as
        notes. ``executed_by`` atualiza ``assigned_to`` quando o agente que de
        fato executou difere do atribuído originalmente.
        """
        conn = self._conn()
        cur = conn.cursor()
        try:
            cur.execute("BEGIN IMMEDIATE")
            cur.execute(
                "SELECT status, job_id, attempt_count FROM tasks WHERE id = ?", (task_id,)
            )
            row = cur.fetchone()
            if (
                not row
                or not can_transition(row[0], TaskStatus.COMPLETED)
                or self._stale_attempt(row[2], expected_attempt)
            ):
                conn.rollback()
                conn.close()
                return False
            job_id = row[1]
            now = self._now()
            fields: dict = {
                "status": TaskStatus.COMPLETED,
                "result": result,
                "notes": notes,
                "completed_at": now,
                "updated_at": now,
            }
            if reviewed_by:
                fields["reviewed_by"] = reviewed_by
            elif row[0] == TaskStatus.REVIEWING:
                # Concluída da revisão sem revisor informado: a revisão não aconteceu.
                fields["reviewed_by"] = None
            if executed_by:
                fields["assigned_to"] = executed_by
            set_clause = ", ".join(f"{k} = ?" for k in fields)
            cur.execute(
                f"UPDATE tasks SET {set_clause} WHERE id = ?",
                (*fields.values(), task_id),
            )
            conn.commit()
            conn.close()
            self._publish(
                TaskCompleted(
                    task_id=task_id,
                    job_id=job_id,
                    result=result,
                    reviewed_by=reviewed_by,
                )
            )
            return True
        except Exception:
            conn.rollback()
            conn.close()
            raise

    def submit_for_review(
        self,
        task_id: int,
        result: str | None = None,
        *,
        expected_attempt: int | None = None,
    ) -> bool:
        """Submete task para review."""
        conn = self._conn()
        cur = conn.cursor()
        try:
            cur.execute("BEGIN IMMEDIATE")
            cur.execute(
                "SELECT status, job_id, assigned_to, attempt_count FROM tasks WHERE id = ?",
                (task_id,),
            )
            row = cur.fetchone()
            if (
                not row
                or not can_transition(row[0], TaskStatus.PENDING_REVIEW)
                or self._stale_attempt(row[3], expected_attempt)
            ):
                conn.rollback()
                conn.close()
                return False
            job_id, executed_by = row[1], row[2]
            cur.execute(
                "UPDATE tasks SET status = ?, result = ?, notes = ?, reviewed_by = NULL, updated_at = ? WHERE id = ?",
                (TaskStatus.PENDING_REVIEW, result, None, self._now(), task_id),
            )
            conn.commit()
            conn.close()
            self._publish(
                TaskSubmittedForReview(
                    task_id=task_id,
                    job_id=job_id,
                    result=result,
                    executed_by=executed_by,
                )
            )
            return True
        except Exception:
            conn.rollback()
            conn.close()
            raise

    def requeue_task_after_review(
        self,
        task_id: int,
        failed_agent: str,
        result: str | None = None,
        notes: str | None = None,
        *,
        expected_attempt: int | None = None,
    ) -> bool:
        """Retorna task avulsa para pending após falha no review, para outro agente."""
        conn = self._conn()
        cur = conn.cursor()
        try:
            cur.execute("BEGIN IMMEDIATE")
            now = self._now()
            cur.execute(
                "SELECT status, failed_agents, attempt_count, job_id FROM tasks WHERE id = ?",
                (task_id,),
            )
            row = cur.fetchone()
            if not row:
                conn.rollback()
                conn.close()
                return False
            if not can_transition(row[0], TaskStatus.PENDING) or self._stale_attempt(
                row[2], expected_attempt
            ):
                conn.rollback()
                conn.close()
                return False
            failed_agents = row[1] or ""
            token = self._failed_agents_token(failed_agent)
            if token not in failed_agents:
                failed_agents += token
            attempt_count = int(row[2] or 0) + 1
            job_id = row[3]
            cur.execute(
                "UPDATE tasks SET status = ?, assigned_to = NULL, result = ?, notes = ?, "
                "reviewed_by = NULL, failed_agents = ?, attempt_count = ?, "
                "started_at = NULL, completed_at = NULL, updated_at = ? WHERE id = ?",
                (TaskStatus.PENDING, result, notes, failed_agents, attempt_count, now, task_id),
            )
            conn.commit()
            conn.close()
            self._publish_requeue(task_id, job_id, notes, failed_agent, attempt_count, False)
            return True
        except Exception:
            conn.rollback()
            conn.close()
            raise

    def rework_task(
        self,
        task_id: int,
        owner: str | None,
        reason: str,
        *,
        result: str | None = None,
        expected_attempt: int | None = None,
        max_reworks: int | None = None,
    ) -> TaskStatus | None:
        """Devolve a entrega rejeitada para ``owner`` refazer (None: a quem estiver disponível).

        Diferente do requeue por falha, ninguém entra em ``failed_agents``: a
        rodada soma ``rework_count``, e a que atinge ``max_reworks`` leva a task a
        ``failed`` na mesma transação, sem janela para um novo claim. A nova
        entrega será outra: ``failed_reviewers`` recomeça vazio. Devolve o estado
        em que a task ficou (``pending`` ou ``failed``), ou None se a tentativa já
        não era a atual.
        """
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT status, attempt_count, rework_count, job_id FROM tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
            if (
                not row
                or not can_transition(row[0], TaskStatus.PENDING)
                or self._stale_attempt(row[1], expected_attempt)
            ):
                return None
            attempt_count = int(row[1] or 0) + 1
            rework_count = int(row[2] or 0) + 1
            job_id = row[3]
            exhausted = max_reworks is not None and rework_count >= max_reworks
            if exhausted:
                reason = f"limite de {max_reworks} entregas rejeitadas atingido: {reason}"
            status = TaskStatus.FAILED if exhausted else TaskStatus.PENDING
            now = self._now()
            conn.execute(
                "UPDATE tasks SET status = ?, assigned_to = ?, result = ?, notes = ?, "
                "reviewed_by = NULL, failed_reviewers = NULL, attempt_count = ?, "
                "rework_count = ?, started_at = NULL, completed_at = ?, updated_at = ? "
                "WHERE id = ?",
                (
                    status,
                    owner,
                    result,
                    reason,
                    attempt_count,
                    rework_count,
                    now if exhausted else None,
                    now,
                    task_id,
                ),
            )
        self._publish_requeue(
            task_id, job_id, reason, owner or "", attempt_count, exhausted, assigned_to=owner
        )
        return status

    def return_review(
        self,
        task_id: int,
        reviewer: str,
        reason: str,
        *,
        expected_attempt: int | None = None,
        exclude_reviewer: bool = True,
    ) -> bool:
        """Revisão sem veredito: a task volta a ``pending_review`` para outro revisor.

        ``reviewer`` entra em ``failed_reviewers`` e não revisa mais esta
        entrega; sem isso, dois revisores sem resposta trocariam a revisão entre
        si sem fim. ``exclude_reviewer=False`` é para o revisor que ficou
        indisponível (rate limit, suspensão): ele pode revisar quando voltar. O
        resultado do executor fica intacto.
        """
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT status, attempt_count, failed_reviewers FROM tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
            if (
                not row
                or not can_transition(row[0], TaskStatus.PENDING_REVIEW)
                or self._stale_attempt(row[1], expected_attempt)
            ):
                return False
            failed_reviewers = row[2] or ""
            token = self._failed_agents_token(reviewer)
            if exclude_reviewer and token not in failed_reviewers:
                failed_reviewers += token
            conn.execute(
                "UPDATE tasks SET status = ?, reviewed_by = NULL, notes = ?, failed_reviewers = ?, "
                "updated_at = ? WHERE id = ?",
                (TaskStatus.PENDING_REVIEW, reason, failed_reviewers or None, self._now(), task_id),
            )
        return True

    def transition_task(
        self,
        task_id: int,
        to_status: TaskStatus | str,
        *,
        result: str | None | object = _UNSET,
        notes: str | None | object = _UNSET,
        approved_by: str | None | object = _UNSET,
        assigned_to: str | None | object = _UNSET,
        expected_attempt: int | None = None,
        expected_status: TaskStatus | str | None = None,
    ) -> bool:
        """Transiciona task para ``to_status`` preservando campos omitidos.

        ``expected_status`` faz compare-and-set do estado de origem: a decisão
        tomada sobre uma leitura anterior não se aplica se a task mudou desde então.
        """
        conn = self._conn()
        cur = conn.cursor()
        try:
            cur.execute("BEGIN IMMEDIATE")
            cur.execute(
                "SELECT status, job_id, attempt_count FROM tasks WHERE id = ?", (task_id,)
            )
            row = cur.fetchone()
            if not row:
                conn.rollback()
                conn.close()
                return False
            if (
                not can_transition(row[0], to_status)
                or self._stale_attempt(row[2], expected_attempt)
                or (expected_status is not None and row[0] != expected_status)
            ):
                conn.rollback()
                conn.close()
                return False
            job_id = row[1]
            now = self._now()
            fields: dict = {"status": to_status, "updated_at": now}
            if to_status in (
                TaskStatus.COMPLETED,
                TaskStatus.FAILED,
                TaskStatus.REJECTED,
                TaskStatus.CANCELLED,
            ):
                fields["completed_at"] = now
            if result is not _UNSET:
                fields["result"] = result
            if notes is not _UNSET:
                fields["notes"] = notes
            if approved_by is not _UNSET:
                fields["approved_by"] = approved_by
            if assigned_to is not _UNSET:
                fields["assigned_to"] = assigned_to
            set_clause = ", ".join(f"{k} = ?" for k in fields)
            cur.execute(
                f"UPDATE tasks SET {set_clause} WHERE id = ?",
                (*fields.values(), task_id),
            )
            conn.commit()
            conn.close()
            if to_status == TaskStatus.APPROVED:
                self._publish(
                    TaskApproved(
                        task_id=task_id,
                        job_id=job_id,
                        approved_by=fields.get("approved_by"),
                    )
                )
            elif to_status == TaskStatus.REJECTED:
                self._publish(
                    TaskRejected(
                        task_id=task_id,
                        job_id=job_id,
                        reason=fields.get("result"),
                    )
                )
            elif to_status == TaskStatus.FAILED:
                self._publish(
                    TaskFailed(
                        task_id=task_id,
                        job_id=job_id,
                        reason=fields.get("result"),
                    )
                )
            return True
        except Exception:
            conn.rollback()
            conn.close()
            raise

    def claim_task(self, agent_name: str, job_id: int | None = None) -> int | None:
        """Reserva atomicamente uma task pending/approved para o agente.

        Tasks de rastreamento de delegação (origin='delegate') nunca são
        reivindicáveis: o ciclo de vida delas pertence ao finalize do delegate.
        """
        conn = self._conn()
        cur = conn.cursor()
        try:
            cur.execute("BEGIN IMMEDIATE")
            job_filter = "AND candidate.job_id = ?" if job_id is not None else ""
            params: list = [agent_name, f"%{self._failed_agents_token(agent_name)}%"]
            if job_id is not None:
                params.insert(1, job_id)
            cur.execute(
                f"""
                SELECT id, job_id FROM tasks AS candidate
                WHERE candidate.status IN (?, ?)
                  AND candidate.origin != 'delegate'
                  AND (candidate.assigned_to = ? OR candidate.assigned_to IS NULL)
                  {job_filter}
                  AND COALESCE(candidate.failed_agents, '') NOT LIKE ?
                  AND NOT EXISTS (
                      SELECT 1
                      FROM task_dependencies AS dependency_edge
                      JOIN tasks AS prerequisite
                        ON prerequisite.id = dependency_edge.depends_on_task_id
                      WHERE dependency_edge.task_id = candidate.id
                        AND prerequisite.status != ?
                  )
                  {EXEC_CLAIM_GATE_SQL}
                ORDER BY candidate.id ASC
                LIMIT 1
                """,
                (
                    TaskStatus.PENDING,
                    TaskStatus.APPROVED,
                    *params,
                    TaskStatus.COMPLETED,
                ),
            )
            row = cur.fetchone()
            if not row:
                conn.rollback()
                conn.close()
                return None
            task_id, job_id = row[0], row[1]
            now = self._now()
            update_params: list = [
                agent_name,
                TaskStatus.IN_PROGRESS,
                now,
                now,
                task_id,
                TaskStatus.PENDING,
                TaskStatus.APPROVED,
                agent_name,
            ]
            update_job_filter = ""
            if job_id is not None:
                update_job_filter = "AND job_id = ?"
                update_params.append(job_id)
            update_params.append(f"%{self._failed_agents_token(agent_name)}%")
            cur.execute(
                f"""
                UPDATE tasks
                SET assigned_to = ?, status = ?, started_at = ?, updated_at = ?
                WHERE id = ?
                  AND status IN (?, ?)
                  AND (assigned_to = ? OR assigned_to IS NULL)
                  {update_job_filter}
                  AND COALESCE(failed_agents, '') NOT LIKE ?
                """,
                tuple(update_params),
            )
            if cur.rowcount != 1:
                conn.rollback()
                conn.close()
                return None
            conn.commit()
            conn.close()
            self._publish(
                TaskStarted(task_id=task_id, job_id=job_id, assigned_to=agent_name)
            )
            return task_id
        except Exception:
            conn.rollback()
            conn.close()
            raise

    def claim_review_task(
        self, agent_name: str, job_id: int | None = None
    ) -> int | None:
        """Reserva atomicamente uma task pending_review para revisão pelo agente."""
        conn = self._conn()
        cur = conn.cursor()
        try:
            cur.execute("BEGIN IMMEDIATE")
            job_filter = "AND job_id = ?" if job_id is not None else ""
            params: list = [agent_name, agent_name, f"%{self._failed_agents_token(agent_name)}%"]
            if job_id is not None:
                params.append(job_id)
            cur.execute(
                f"""
                SELECT id, job_id FROM tasks
                WHERE status = ?
                  AND (assigned_to IS NULL OR assigned_to != ?)
                  AND (reviewed_by IS NULL OR reviewed_by != ?)
                  AND COALESCE(failed_reviewers, '') NOT LIKE ?
                  {job_filter}
                  {REVIEW_CLAIM_GATE_SQL}
                ORDER BY id ASC
                LIMIT 1
                """,
                (TaskStatus.PENDING_REVIEW, *params),
            )
            row = cur.fetchone()
            if not row:
                conn.rollback()
                conn.close()
                return None
            task_id, job_id = row[0], row[1]
            cur.execute(
                "UPDATE tasks SET status = ?, reviewed_by = ?, updated_at = ? WHERE id = ?",
                (TaskStatus.REVIEWING, agent_name, self._now(), task_id),
            )
            conn.commit()
            conn.close()
            self._publish(
                TaskReviewStarted(
                    task_id=task_id, job_id=job_id, reviewed_by=agent_name
                )
            )
            return task_id
        except Exception:
            conn.rollback()
            conn.close()
            raise

    def can_reassign_task(self, task_id: int, candidate_agents: list[str]) -> bool:
        """Retorna True quando algum candidato ainda pode assumir a task."""
        return self._has_candidate(task_id, candidate_agents, "failed_agents")

    def can_review_task(self, task_id: int, candidate_agents: list[str]) -> bool:
        """Retorna True quando algum candidato ainda pode revisar a task."""
        return self._has_candidate(task_id, candidate_agents, "failed_reviewers")

    def _has_candidate(self, task_id: int, candidate_agents: list[str], column: str) -> bool:
        """Algum candidato fora da lista de agentes que já falharam na task (``column``)."""
        if not candidate_agents:
            return False
        conn = self._conn()
        try:
            cur = conn.cursor()
            cur.execute(f"SELECT {column} FROM tasks WHERE id = ?", (task_id,))
            row = cur.fetchone()
        except sqlite3.Error:
            conn.close()
            return True
        conn.close()
        if not row:
            return False
        failed = row[0] or ""
        return any(self._failed_agents_token(a) not in failed for a in candidate_agents)
