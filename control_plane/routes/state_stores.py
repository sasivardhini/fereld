from fastapi import APIRouter, HTTPException, Query, Body
from typing import Any, Dict
from ..database import Database

router = APIRouter(prefix="/v1/stores")

# Distributed Dict (openmodal.Dict) Endpoints
@router.get("/dict/{dict_name}/{key}")
async def get_dict_key(dict_name: str, key: str):
    val = Database.kv_get(dict_name, key)
    if val is None:
        raise HTTPException(status_code=404, detail="Key not found in Dict")
    return {"key": key, "value": val}

@router.put("/dict/{dict_name}/{key}")
async def set_dict_key(dict_name: str, key: str, payload: Dict[str, Any] = Body(...)):
    val = payload.get("value")
    Database.kv_set(dict_name, key, val)
    return {"status": "OK", "key": key}

@router.delete("/dict/{dict_name}/{key}")
async def delete_dict_key(dict_name: str, key: str):
    success = Database.kv_delete(dict_name, key)
    if not success:
        raise HTTPException(status_code=404, detail="Key not found")
    return {"status": "DELETED"}

@router.get("/dict/{dict_name}")
async def get_entire_dict(dict_name: str):
    data = Database.kv_get_all(dict_name)
    return {"dict_name": dict_name, "items": data}

# Distributed Queue (openmodal.Queue) Endpoints
@router.post("/queue/{queue_name}/put")
async def queue_put_item(queue_name: str, payload: Dict[str, Any] = Body(...)):
    item = payload.get("item")
    Database.queue_put(queue_name, item)
    return {"status": "QUEUED"}

@router.post("/queue/{queue_name}/pop")
async def queue_pop_item(queue_name: str):
    item = Database.queue_pop(queue_name)
    if item is None:
        return {"empty": True, "item": None}
    return {"empty": False, "item": item}

@router.get("/queue/{queue_name}/size")
async def get_queue_size(queue_name: str):
    size = Database.queue_size(queue_name)
    return {"queue_name": queue_name, "size": size}

