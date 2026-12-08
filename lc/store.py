"""SQLite store: one row per LoRA file content (fingerprint) holding its counts.

Counts are kept in memory and written through on every change.
The path is only the last place the file was seen, so renaming or moving a LoRA keeps its stats.
"""
import logging
import os
import sqlite3
import threading
import time

import folder_paths

from .fingerprint import fingerprint

LOG = "[lora-companion]"

SCHEMA = """
CREATE TABLE IF NOT EXISTS loras (
  id INTEGER PRIMARY KEY,
  fingerprint TEXT NOT NULL UNIQUE,
  path TEXT,
  size INTEGER,
  mtime_ns INTEGER,
  first_seen REAL NOT NULL,
  last_seen REAL NOT NULL,
  uses INTEGER NOT NULL DEFAULT 0,
  likes INTEGER NOT NULL DEFAULT 0,
  dislikes INTEGER NOT NULL DEFAULT 0,
  last_used REAL
);
"""


class Store:

  def __init__(self, db_path):
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    self.lock = threading.RLock()
    self.db = sqlite3.connect(db_path, check_same_thread=False, isolation_level=None)
    self.db.execute("PRAGMA journal_mode=WAL")
    self.db.execute("PRAGMA synchronous=NORMAL")
    self.db.executescript(SCHEMA)
    # relname -> (size, mtime_ns, lora_id)
    self.path_cache = {}
    # lora_id -> {"uses": n, "likes": n, "dislikes": n, "last_used": ts}, LoRAs with any count only
    self.totals = {}
    for lid, path, size, mtime_ns, uses, likes, dislikes, last_used in self.db.execute(
        "SELECT id, path, size, mtime_ns, uses, likes, dislikes, last_used FROM loras"):
      if path is not None:
        self.path_cache[path] = (size, mtime_ns, lid)
      if uses or likes or dislikes:
        self.totals[lid] = {"uses": uses, "likes": likes, "dislikes": dislikes, "last_used": last_used}

  def _totals(self, lid):
    t = self.totals.get(lid)
    if t is None:
      t = self.totals[lid] = {"uses": 0, "likes": 0, "dislikes": 0, "last_used": None}
    return t

  # --- identity ---

  def resolve(self, relname, compute=True):
    """lora_id for a file in the loras folder, fingerprinting it when new or changed."""
    full = folder_paths.get_full_path("loras", relname)
    if full is None:
      return None
    try:
      st = os.stat(full)
    except OSError:
      return None
    with self.lock:
      hit = self.path_cache.get(relname)
      if hit and hit[0] == st.st_size and hit[1] == st.st_mtime_ns:
        return hit[2]
    if not compute:
      return None
    try:
      fp = fingerprint(full)
    except OSError as e:
      logging.warning("%s cannot read %s: %s", LOG, full, e)
      return None
    now = time.time()
    with self.lock:
      row = self.db.execute("SELECT id, path FROM loras WHERE fingerprint=?", (fp,)).fetchone()
      if row:
        lid, old_path = row
        self.db.execute("UPDATE loras SET path=?, size=?, mtime_ns=?, last_seen=? WHERE id=?",
                        (relname, st.st_size, st.st_mtime_ns, now, lid))
        # Identical copies under two names share one row; only a vanished old path is a rename.
        if old_path and old_path != relname and folder_paths.get_full_path("loras", old_path) is None:
          self.path_cache.pop(old_path, None)
          if lid in self.totals:
            logging.info("%s %s is now %s", LOG, old_path, relname)
      else:
        lid = self.db.execute(
          "INSERT INTO loras(fingerprint, path, size, mtime_ns, first_seen, last_seen) VALUES(?,?,?,?,?,?)",
          (fp, relname, st.st_size, st.st_mtime_ns, now, now)).lastrowid
      # Another row may still claim this path (file replaced by a different one): unlink it.
      self.db.execute("UPDATE loras SET path=NULL WHERE path=? AND id<>?", (relname, lid))
      self.path_cache[relname] = (st.st_size, st.st_mtime_ns, lid)
      return lid

  def warm(self):
    """Fingerprint every LoRA file not seen yet (run in a background thread)."""
    t0 = time.perf_counter()
    n = 0
    for relname in folder_paths.get_filename_list("loras"):
      if self.resolve(relname, compute=False) is None:
        if self.resolve(relname) is not None:
          n += 1
    if n:
      logging.info("%s fingerprinted %d LoRA files in %.1fs", LOG, n, time.perf_counter() - t0)

  # --- reads ---

  def stats_for_id(self, lid):
    t = self.totals.get(lid)
    return dict(t) if t else {"uses": 0, "likes": 0, "dislikes": 0, "last_used": None}

  def stats(self, relname):
    lid = self.resolve(relname)
    return None if lid is None else self.stats_for_id(lid)

  def all_stats(self):
    """relname -> stats for every current LoRA file that has any count."""
    out = {}
    for relname in folder_paths.get_filename_list("loras"):
      lid = self.resolve(relname)
      if lid is not None and lid in self.totals:
        out[relname] = self.stats_for_id(lid)
    return out

  # --- writes ---

  def record_uses(self, relnames):
    """Counts one run for each LoRA. Returns {relname: stats} of the changed LoRAs."""
    now = time.time()
    changed = {}
    for relname in relnames:
      lid = self.resolve(relname)
      if lid is not None:
        changed[relname] = lid
    # Identical copies under two names are one LoRA: count it once, but push both names.
    lids = set(changed.values())
    with self.lock:
      self.db.executemany("UPDATE loras SET uses=uses+1, last_used=? WHERE id=?", [(now, lid) for lid in lids])
      for lid in lids:
        t = self._totals(lid)
        t["uses"] += 1
        t["last_used"] = now
      return {r: self.stats_for_id(lid) for r, lid in changed.items()}

  def vote(self, relname, kind, delta):
    if kind not in ("like", "dislike") or delta not in (1, -1):
      raise ValueError("bad vote")
    lid = self.resolve(relname)
    if lid is None:
      return None
    col = kind + "s"
    with self.lock:
      t = self._totals(lid)
      if delta < 0 and t[col] <= 0:
        return self.stats_for_id(lid)
      self.db.execute(f"UPDATE loras SET {col}={col}+? WHERE id=?", (delta, lid))
      t[col] += delta
      return self.stats_for_id(lid)
