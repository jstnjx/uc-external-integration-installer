"""Sequential update batches with explicit outcomes and safe cancellation."""
from __future__ import annotations

import threading


class Batch:
    def __init__(self, parent, items, stop_on_error=True, persist=None):
        self.parent = parent
        self.items = items
        self.stop_on_error = stop_on_error
        self.lock = threading.Lock()
        self.stopping = threading.Event()
        self.persist = persist
        self.outcomes = {i["instance_id"]: "queued" for i in items}

    def stop(self):
        self.stopping.set()
        self.save()

    def save(self):
        if self.persist:
            self.persist(self.view())

    def view(self):
        with self.lock:
            return {"id": self.parent.id, "status": self.parent.status,
                    "stop_requested": self.stopping.is_set(), "stop_on_error": self.stop_on_error,
                    "items": [{**{k: row[k] for k in ("instance_id", "name", "installed_version", "version", "port") if k in row},
                               "job_id": row["job"].id, "outcome": self.outcomes[row["instance_id"]],
                               "progress": row["job"].to_dict().get("progress", 0)}
                              for row in self.items]}

    def run(self, execute):
        failures = sum(v == 'error' for v in self.outcomes.values())
        completed = sum(v == 'success' for v in self.outcomes.values())
        for index, row in enumerate(self.items):
            job = row["job"]
            iid = row["instance_id"]
            if self.outcomes[iid] != "queued":
                continue
            with self.lock:
                skipped = self.stopping.is_set() or (failures and self.stop_on_error)
                self.outcomes[iid] = "skipped" if skipped else "running"
            self.save()
            if skipped:
                job.finish("error", "Skipped: batch stopped or previous update failed")
                self.parent.log(f"Skipped {iid}")
                continue
            self.parent.stage(int(index / len(self.items) * 100), f"Updating {row['name']}")
            self.parent.log(f"Updating {iid}: {row['installed_version']} -> {row['version']}")
            try:
                execute(row)
                if job.status == "running":
                    job.finish("error", "Update worker returned without an outcome")
            except Exception as exc:
                job.finish("error", f"Update failed ({type(exc).__name__})")
            with self.lock:
                self.outcomes[iid] = "success" if job.status == "success" else "error"
            self.save()
            if job.status == "success":
                completed += 1
                self.parent.log(f"Updated {iid}")
            else:
                failures += 1
                self.parent.log(f"Failed {iid}; see member operation")
        skipped = len(self.items) - completed - failures
        self.parent.finish("success" if completed == len(self.items) else "error",
                           f"{completed} updated, {failures} failed, {skipped} skipped")
        self.save()
