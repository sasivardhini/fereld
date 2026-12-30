# Fereld Container Runner
import sys
import os
import json
import inspect
import base64
import asyncio
import threading
sys.path.insert(0, "/workspace")

import cloudpickle
import traceback


def _to_json_safe(obj):
    if obj is None or isinstance(obj, (bool, int, float, str)):
        return obj
    if isinstance(obj, bytes):
        return obj.decode("utf-8", errors="replace")
    if isinstance(obj, (list, tuple, set)):
        return [_to_json_safe(x) for x in obj]
    if isinstance(obj, dict):
        return {str(k): _to_json_safe(v) for k, v in obj.items()}
    return repr(obj)


def _write_result(result_obj, json_value):
    with open("/workspace/result.pkl", "wb") as f:
        cloudpickle.dump(result_obj, f)
    with open("/workspace/result.json", "w") as jf:
        json.dump({"ok": True, "value": json_value}, jf)


def _resolve_asgi_app(asgi_app):
    app_callable = asgi_app
    if inspect.isfunction(asgi_app) or inspect.ismethod(asgi_app):
        try:
            sig = inspect.signature(asgi_app)
        except (TypeError, ValueError):
            sig = None
        if sig is not None and len(sig.parameters) == 0:
            # A setup/factory failure must fail the task with its own traceback.
            app_callable = asgi_app()
    return app_callable


async def run_asgi_request(asgi_app, req_info):
    raw_query = (
        base64.b64decode(req_info["query_string_b64"])
        if "query_string_b64" in req_info
        else req_info.get("query_string", b"")
    )
    if isinstance(raw_query, str):
        raw_query = raw_query.encode("utf-8")

    raw_body = (
        base64.b64decode(req_info["body_b64"])
        if "body_b64" in req_info
        else req_info.get("body", b"")
    )
    if isinstance(raw_body, str):
        raw_body = raw_body.encode("utf-8")

    raw_headers = []
    for k, v in req_info.get("headers", []):
        kb = k if isinstance(k, bytes) else str(k).lower().encode("latin1")
        vb = v if isinstance(v, bytes) else str(v).encode("latin1")
        raw_headers.append((kb, vb))

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": req_info.get("method", "GET"),
        "scheme": "http",
        "path": req_info.get("path", "/"),
        "raw_path": req_info.get("path", "/").encode("latin1"),
        "query_string": raw_query,
        "headers": raw_headers,
        "client": ("127.0.0.1", 12345),
        "server": ("127.0.0.1", 80),
        "root_path": req_info.get("root_path", ""),
    }

    body_sent = False

    async def receive():
        nonlocal body_sent
        if not body_sent:
            body_sent = True
            return {"type": "http.request", "body": raw_body, "more_body": False}
        return {"type": "http.request", "body": b"", "more_body": False}

    response_status = 200
    response_headers = []
    response_body = bytearray()

    async def send(message):
        nonlocal response_status, response_headers, response_body
        mtype = message["type"]
        if mtype == "http.response.start":
            response_status = message["status"]
            response_headers = [
                (k.decode("latin1") if isinstance(k, bytes) else str(k),
                 v.decode("latin1") if isinstance(v, bytes) else str(v))
                for k, v in message.get("headers", [])
            ]
        elif mtype == "http.response.body":
            response_body.extend(message.get("body", b""))

    app_callable = _resolve_asgi_app(asgi_app)
    if inspect.iscoroutine(app_callable):
        app_callable = await app_callable

    res = app_callable(scope, receive, send)
    if inspect.iscoroutine(res):
        await res

    return {
        "status_code": response_status,
        "headers": response_headers,
        "body": bytes(response_body)
    }


async def run_asgi_websocket(asgi_app, ws_scope):
    loop = asyncio.get_running_loop()
    incoming_q = asyncio.Queue()

    def _stdin_reader():
        try:
            while True:
                line = sys.stdin.readline()
                if not line:
                    loop.call_soon_threadsafe(
                        incoming_q.put_nowait, {"type": "websocket.disconnect", "code": 1000}
                    )
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    frame = json.loads(line)
                    if "bytes_b64" in frame:
                        frame["bytes"] = base64.b64decode(frame.pop("bytes_b64"))
                    loop.call_soon_threadsafe(incoming_q.put_nowait, frame)
                except Exception:
                    pass
        except Exception:
            loop.call_soon_threadsafe(
                incoming_q.put_nowait, {"type": "websocket.disconnect", "code": 1006}
            )

    t = threading.Thread(target=_stdin_reader, daemon=True)
    t.start()

    raw_query = base64.b64decode(ws_scope.get("query_string_b64", ""))
    raw_headers = [
        (str(k).lower().encode("latin1"), str(v).encode("latin1"))
        for k, v in ws_scope.get("headers", [])
    ]
    path_val = ws_scope.get("path", "/")
    client_val = tuple(ws_scope.get("client", ["127.0.0.1", 12345]))
    server_val = tuple(ws_scope.get("server", ["127.0.0.1", 8080]))
    scope = {
        "type": "websocket",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "scheme": "ws",
        "path": path_val,
        "raw_path": path_val.encode("latin1"),
        "query_string": raw_query,
        "headers": raw_headers,
        "client": client_val,
        "server": server_val,
        "root_path": ws_scope.get("root_path", ""),
        "subprotocols": [],
    }

    has_connected = False

    async def receive():
        nonlocal has_connected
        if not has_connected:
            has_connected = True
            return {"type": "websocket.connect"}
        return await incoming_q.get()

    async def send(message):
        mtype = message.get("type")
        out = {"type": mtype}
        if mtype == "websocket.accept":
            if message.get("subprotocol"):
                out["subprotocol"] = message["subprotocol"]
        elif mtype == "websocket.send":
            if "text" in message and message["text"] is not None:
                out["text"] = message["text"]
            elif "bytes" in message and message["bytes"] is not None:
                out["bytes_b64"] = base64.b64encode(message["bytes"]).decode("ascii")
        elif mtype == "websocket.close":
            out["code"] = message.get("code", 1000)
        print("__OM_ASGI_WS__" + json.dumps(out) + "__OM_END__", flush=True)

    app_callable = _resolve_asgi_app(asgi_app)
    if inspect.iscoroutine(app_callable):
        app_callable = await app_callable

    res = app_callable(scope, receive, send)
    if inspect.iscoroutine(res):
        await res


def main():
    try:
        with open("/workspace/payload.pkl", "rb") as f:
            try:
                data = cloudpickle.load(f)
            except (TypeError, ValueError, AttributeError, SystemError) as exc:
                raise RuntimeError(
                    f"This container (Python {sys.version_info.major}.{sys.version_info.minor}) could not read the function. "
                    "Its Python version must match the one that sent it. Leave out image= to match automatically. "
                    f"Original error: {type(exc).__name__}: {exc}"
                ) from exc

        func = data["func"]
        args = data.get("args", ())
        kwargs = data.get("kwargs", {})
        is_asgi = data.get("is_asgi", False) or getattr(func, "__fereld_asgi__", False)

        inv = None
        if os.path.exists("/workspace/invocation.json"):
            with open("/workspace/invocation.json", "r") as invf:
                inv = json.load(invf)

        if inv:
            mode = inv.get("mode", "")
            if mode == "asgi_ws":
                asyncio.run(run_asgi_websocket(func, inv.get("ws_scope") or {}))
                _write_result({"ws_closed": True}, {"ws_closed": True})
                sys.exit(0)
            elif mode == "asgi_http":
                result = asyncio.run(run_asgi_request(func, inv.get("asgi_request") or {}))
                json_asgi = {
                    "status_code": result["status_code"],
                    "headers": result["headers"],
                    "body_b64": base64.b64encode(result["body"]).decode("ascii"),
                }
                _write_result(result, json_asgi)
                sys.exit(0)
            elif mode == "llm":
                candidate_kwargs = inv.get("candidate_kwargs") or {}
                sig = inspect.signature(func)
                has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
                if has_varkw:
                    kwargs = {k: v for k, v in candidate_kwargs.items() if v is not None}
                else:
                    kwargs = {k: v for k, v in candidate_kwargs.items() if k in sig.parameters}
                args = ()
            elif mode == "web":
                web_kwargs = inv.get("kwargs") or {}
                sig = inspect.signature(func)
                param_names = list(sig.parameters.keys())
                if (
                    len(param_names) == 1
                    and param_names[0] not in web_kwargs
                    and not any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
                ):
                    args = (web_kwargs,)
                    kwargs = {}
                else:
                    args = ()
                    kwargs = web_kwargs

        if is_asgi and "asgi_request" in data:
            req_info = data["asgi_request"]
            result = asyncio.run(run_asgi_request(func, req_info))
            json_asgi = {
                "status_code": result["status_code"],
                "headers": result["headers"],
                "body_b64": base64.b64encode(result["body"]).decode("ascii"),
            }
            _write_result(result, json_asgi)
            sys.exit(0)

        # Execute target function
        result = func(*args, **kwargs)

        # Check if function is a generator (LLM Token Streaming / yield)
        is_gen = inspect.isgenerator(result) or (
            hasattr(result, "__iter__") and hasattr(result, "__next__") and not isinstance(result, (list, tuple, dict, set, str, bytes))
        )

        if is_gen:
            for item in result:
                item_bytes = cloudpickle.dumps(item)
                b64 = base64.b64encode(item_bytes).decode("utf-8")
                json_b64 = base64.b64encode(json.dumps(_to_json_safe(item)).encode("utf-8")).decode("ascii")
                print(f"__OM_YIELD__{b64}__OM_YIELD_JSON__{json_b64}__OM_END__", flush=True)

            _write_result("__OM_GEN_COMPLETE__", "__OM_GEN_COMPLETE__")
        else:
            _write_result(result, _to_json_safe(result))

        sys.exit(0)
    except Exception as e:
        import json as _json
        print("\n[Container Exception Caught]:", file=sys.stderr)
        tb_str = traceback.format_exc()
        traceback.print_exc(file=sys.stderr)
        try:
            tb_obj = sys.exc_info()[2]
            frames = []
            last_picklable_locals = {}
            cur = tb_obj
            while cur is not None:
                f = cur.tb_frame
                loc_reprs = {}
                cur_picklable = {}
                for lk, lv in list(f.f_locals.items())[:30]:
                    if lk.startswith("__") and lk.endswith("__"):
                        continue
                    try:
                        loc_reprs[str(lk)] = repr(lv)[:300]
                    except Exception:
                        loc_reprs[str(lk)] = "<unrepresentable>"
                    try:
                        cloudpickle.dumps(lv)
                        cur_picklable[str(lk)] = lv
                    except Exception:
                        pass
                frames.append({
                    "filename": f.f_code.co_filename,
                    "function": f.f_code.co_name,
                    "lineno": cur.tb_lineno,
                    "locals": loc_reprs,
                })
                last_picklable_locals = cur_picklable
                cur = cur.tb_next

            with open("/workspace/debug_context.json", "w") as df:
                _json.dump({
                    "exception_type": type(e).__name__,
                    "exception_message": str(e),
                    "traceback": tb_str,
                    "frames": frames,
                }, df)

            hold_sec = float(os.environ.get("FERELD_DEBUG_HOLD_SECONDS", "0") or 0)
            if hold_sec > 0:
                try:
                    with open("/workspace/debug_locals.pkl", "wb") as lf:
                        cloudpickle.dump({"locals": last_picklable_locals, "frames": frames}, lf)
                except Exception:
                    pass
        except Exception:
            pass
        sys.exit(1)

if __name__ == "__main__":
    main()
