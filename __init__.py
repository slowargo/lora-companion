"""lora-companion: LoRA usage counts, like/dislike counters and Power Lora Loader UI extras.

No graph nodes. Backend: counts successful runs per LoRA (SQLite in user/lora-companion/stats.db)
and serves /lora-companion/* routes. Frontend (web/lora_companion.js) extends rgthree's
Power Lora Loader info dialog and LoRA chooser without patching rgthree.
"""
import asyncio
import concurrent.futures
import logging
import os
import threading

import folder_paths
import execution
from aiohttp import web
from server import PromptServer

from .lc.store import Store, LOG
from .lc.scan import used_loras
from .lc.fingerprint import lora_type
from .lc import backfill
from .lc import downloader

NODE_CLASS_MAPPINGS = {}
NODE_DISPLAY_NAME_MAPPINGS = {}
WEB_DIRECTORY = "./web"

STORE = Store(os.path.join(folder_paths.get_user_directory(), "lora-companion", "stats.db"))
_worker = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="lora-companion")
_pending = 0  # _worker tasks submitted and not finished (hot_reload_busy)
_pending_lock = threading.Lock()


def _task_done(_):
  global _pending
  with _pending_lock:
    _pending -= 1


def _submit(fn, *args):
  global _pending
  with _pending_lock:
    _pending += 1
  fut = _worker.submit(fn, *args)
  fut.add_done_callback(_task_done)
  return fut


def _push(stats):
  if stats:
    PromptServer.instance.send_sync("lora-companion.stats", {"stats": stats})


def _record(prompt, prompt_id, outputs, cached, executed):
  try:
    uses = used_loras(prompt, outputs, cached, folder_paths.get_filename_list("loras"), executed)
    if uses:
      _push(STORE.record_uses(uses, prompt_id))
    else:
      STORE.last_prompt_id = prompt_id
  except Exception:
    logging.exception("%s failed to record LoRA usage", LOG)


def _after_execute(executor, prompt, prompt_id, outputs, executed):
  ok = False
  cached = []
  for event, data in getattr(executor, "status_messages", None) or []:
    if data.get("prompt_id") != prompt_id:
      continue
    if event == "execution_success":
      ok = True
    elif event == "execution_cached":
      cached = data.get("nodes") or []
  if ok:
    _submit(_record, prompt, prompt_id, list(outputs or []), cached,
            None if executed is None else set(executed))


# The per-node execution.execute() gets the prompt's `executed` set (nodes actually computed this
# run; cache hits are served without it and lazily skipped branches never run). Capture that set
# object so the run's real participants are known.
_tls = threading.local()
# Hot reload re-runs this module: wrap the original, not the previous copy of this wrapper.
_orig_execute_node = getattr(execution.execute, "_lc_orig", execution.execute)


async def _execute_node(*args, **kwargs):
  if getattr(_tls, "capturing", False):
    _tls.calls += 1
  if getattr(_tls, "capturing", False) and _tls.executed is None:
    ex = args[5] if len(args) > 5 else kwargs.get("executed")
    if isinstance(ex, set):
      _tls.executed = ex
  return await _orig_execute_node(*args, **kwargs)


_execute_node._lc_orig = _orig_execute_node
execution.execute = _execute_node
_warned = []


def _warn_capture_once():
  if not _warned:
    _warned.append(1)
    logging.warning("%s could not capture the executed-node set; counting by graph reachability", LOG)

_orig_execute = getattr(execution.PromptExecutor.execute, "_lc_orig", execution.PromptExecutor.execute)


def _execute(self, prompt, prompt_id, extra_data={}, execute_outputs=[], *args, **kwargs):
  _tls.capturing = True
  _tls.executed = None
  _tls.calls = 0
  try:
    result = _orig_execute(self, prompt, prompt_id, extra_data, execute_outputs, *args, **kwargs)
  finally:
    _tls.capturing = False
  executed = _tls.executed
  _tls.executed = None
  if executed is None:
    if _tls.calls == 0:
      executed = set()  # nothing ran: every output was cached
    else:
      _warn_capture_once()  # execution.execute changed its signature: fall back to graph walk
  try:
    _after_execute(self, prompt, prompt_id, execute_outputs, executed)
  except Exception:
    logging.exception("%s post-execute hook failed", LOG)
  return result


_execute._lc_orig = _orig_execute
execution.PromptExecutor.execute = _execute

# Fingerprint all LoRA files once in the background so the chooser counts and renamed files are
# ready without a delay on first use. Delayed so it does not compete with startup model loads.
_warm = threading.Timer(20.0, lambda: _submit(STORE.warm))
_warm.daemon = True
_warm.start()

# Started late so a resumed job's rgthree info call finds the server listening.
DOWNLOADER = downloader.Downloader()
_dl_start = threading.Timer(10.0, DOWNLOADER.start)
_dl_start.daemon = True
_dl_start.start()


# Hooks for comfyui-slowargo_hot_reload (looked up by name; unused without it).
def hot_reload_busy():
  # A new copy's downloader would restart a running download from scratch, and a submit/action still
  # in its worker thread would land in the old copy's job list (then overwritten by the new one).
  # A record/vote still queued on _worker (a run's record is submitted before the queue looks idle)
  # would commit after the new copy loaded its totals, which then miss it: wait for all of them.
  return _pending > 0 or _dl_inflight > 0 or DOWNLOADER.busy()


def hot_reload_unload():
  # Called on this copy after a new one loaded; hot_reload_busy() made sure _worker is idle.
  _warm.cancel()
  _dl_start.cancel()
  DOWNLOADER.stop()
  _worker.shutdown(wait=False)

routes = PromptServer.instance.routes


def _run(fn, *args):
  return asyncio.wrap_future(_submit(fn, *args))


@routes.get("/lora-companion/stats")
async def api_all_stats(request):
  return web.json_response({"stats": await _run(STORE.all_stats)})


@routes.get("/lora-companion/info")
async def api_info(request):
  file = request.query.get("file")
  if not file:
    return web.json_response({"error": "file required"}, status=400)

  def work():
    full = folder_paths.get_full_path("loras", file)
    if full is None:
      return None
    return {"file": file, "stats": STORE.stats(file), "loraType": lora_type(full)}

  data = await _run(work)
  if data is None:
    return web.json_response({"error": "not found"}, status=404)
  return web.json_response(data)


@routes.post("/lora-companion/backfill")
async def api_backfill(request):
  """Backfill uses from output PNG metadata. ?apply=1 writes; default is a dry run.
  Optional JSON body {"aliases": {"old lora name": "current relative path"}} for renamed files."""
  apply = request.query.get("apply") == "1"
  try:
    body = await request.json() if request.can_read_body else {}
  except ValueError:
    return web.json_response({"error": "bad request"}, status=400)
  aliases = body.get("aliases") if isinstance(body, dict) else None
  if aliases is not None and not (isinstance(aliases, dict)
                                  and all(isinstance(k, str) and isinstance(v, str) for k, v in aliases.items())):
    return web.json_response({"error": "aliases must map old name -> current name"}, status=400)
  summary = await _run(backfill.run, STORE, not apply, None, aliases)
  if apply:
    await _run(lambda: _push(STORE.all_stats()))
  return web.json_response(summary)


@routes.post("/lora-companion/vote")
async def api_vote(request):
  try:
    body = await request.json()
  except ValueError:
    return web.json_response({"error": "bad request"}, status=400)
  if not isinstance(body, dict):
    return web.json_response({"error": "bad request"}, status=400)
  file, kind, delta = body.get("file"), body.get("kind"), body.get("delta")
  if kind not in ("like", "dislike") or delta not in (1, -1) or not isinstance(file, str):
    return web.json_response({"error": "bad request"}, status=400)
  stats = await _run(STORE.vote, file, kind, delta)
  if stats is None:
    return web.json_response({"error": "not found"}, status=404)
  _push({file: stats})
  return web.json_response({"file": file, "stats": stats})


_PAGE = os.path.join(os.path.dirname(__file__), "page", "downloader.html")


@routes.get("/lora-companion/downloader")
async def dl_page(request):
  return web.FileResponse(_PAGE, headers={"Cache-Control": "no-cache"})


_dl_inflight = 0  # _dl_call()s whose worker thread has not returned; only touched on the event loop


async def _dl_call(fn, *args):
  global _dl_inflight
  _dl_inflight += 1
  try:
    return web.json_response(await asyncio.to_thread(fn, *args))
  except (ValueError, KeyError, OSError) as e:  # requests errors are OSErrors
    return web.json_response({"error": str(e)}, status=400)
  finally:
    _dl_inflight -= 1


async def _body(request):
  try:
    body = await request.json()
  except ValueError:
    body = None
  return body if isinstance(body, dict) else {}


@routes.get("/lora-companion/dl/config")
async def dl_get_config(request):
  return await _dl_call(downloader.public_config)


@routes.post("/lora-companion/dl/config")
async def dl_set_config(request):
  return await _dl_call(downloader.save_config, await _body(request))


@routes.get("/lora-companion/dl/resolve")
async def dl_resolve(request):
  return await _dl_call(downloader.resolve, request.query.get("url", ""), request.query.get("file_id", ""))


@routes.get("/lora-companion/dl/jobs")
async def dl_jobs(request):
  return web.json_response({"jobs": DOWNLOADER.list()})


@routes.post("/lora-companion/dl/jobs")
async def dl_submit(request):
  b = await _body(request)
  return await _dl_call(DOWNLOADER.submit, str(b.get("url", "")), str(b.get("subdir", "")),
                        str(b.get("stem", "")), str(b.get("note", "")), str(b.get("file_id", "")))


@routes.post("/lora-companion/dl/jobs/{id}/{action}")
async def dl_action(request):
  action = request.match_info["action"]
  if action not in ("cancel", "retry", "remove"):
    return web.json_response({"error": "bad action"}, status=400)
  return await _dl_call(lambda: DOWNLOADER.action(request.match_info["id"], action) or {"ok": True})


@routes.post("/lora-companion/dl/clear")
async def dl_clear(request):
  return await _dl_call(lambda: DOWNLOADER.clear_finished() or {"ok": True})
