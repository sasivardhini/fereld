import os
import time
import uuid
import cloudpickle
from multiprocessing import shared_memory
from typing import Any, Optional, Tuple, Union, Dict

SHM_DIR = os.getenv("OPENMODAL_SHM_DIR", "/tmp/openmodal_shm")
os.makedirs(SHM_DIR, exist_ok=True)

class ObjectRef:
    """
    Handle to an immutable shared-memory object in OpenModal's Plasma-grade Object Store.
    Enables zero-copy sharing of multi-gigabyte numpy arrays, PyTorch tensors, and dataframes
    between functions and worker processes via /dev/shm.
    """
    def __init__(
        self,
        object_id: str,
        size_bytes: int,
        shm_name: str,
        dtype: Optional[str] = None,
        shape: Optional[Tuple[int, ...]] = None,
        is_numpy: bool = False,
        created_at: Optional[float] = None
    ):
        self.object_id = object_id
        self.size_bytes = size_bytes
        self.shm_name = shm_name
        self.dtype = dtype
        self.shape = shape
        self.is_numpy = is_numpy
        self.created_at = created_at or time.time()

    def release(self):
        """Unlinks the shared memory buffer from the operating system."""
        try:
            shm = shared_memory.SharedMemory(name=self.shm_name)
            shm.close()
            shm.unlink()
        except Exception:
            pass
        file_path = os.path.join(SHM_DIR, self.shm_name)
        if os.path.exists(file_path):
            try:
                os.remove(file_path)
            except Exception:
                pass

    def to_dict(self) -> Dict[str, Any]:
        return {
            "object_id": self.object_id,
            "size_bytes": self.size_bytes,
            "shm_name": self.shm_name,
            "dtype": self.dtype,
            "shape": list(self.shape) if self.shape else None,
            "is_numpy": self.is_numpy,
            "created_at": self.created_at
        }

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "ObjectRef":
        return cls(
            object_id=d["object_id"],
            size_bytes=d["size_bytes"],
            shm_name=d["shm_name"],
            dtype=d.get("dtype"),
            shape=tuple(d["shape"]) if d.get("shape") else None,
            is_numpy=d.get("is_numpy", False),
            created_at=d.get("created_at")
        )

    def __repr__(self) -> str:
        type_desc = f"ndarray[{self.dtype}, shape={self.shape}]" if self.is_numpy else f"{self.dtype or 'Python Object'}"
        return f"<ObjectRef id={self.object_id} type={type_desc} size={self.size_bytes / 1024:.1f}KB>"


def put(obj: Any) -> ObjectRef:
    """
    Puts an object into the OpenModal shared-memory object store.
    Returns an ObjectRef that can be passed to remote functions for zero-copy access.
    """
    obj_id = f"om_shm_{uuid.uuid4().hex[:12]}"
    file_path = os.path.join(SHM_DIR, obj_id)

    # Check for numpy array (zero-copy buffer allocation)
    try:
        import numpy as np
        if isinstance(obj, np.ndarray):
            shape = obj.shape
            dtype_str = str(obj.dtype)
            size_bytes = obj.nbytes
            try:
                shm = shared_memory.SharedMemory(name=obj_id, create=True, size=max(size_bytes, 1))
                shm_arr = np.ndarray(shape, dtype=obj.dtype, buffer=shm.buf)
                shm_arr[:] = obj[:]
                shm.close()
            except Exception:
                pass
            with open(file_path, "wb") as f:
                f.write(obj.tobytes())
            return ObjectRef(
                object_id=obj_id,
                size_bytes=size_bytes,
                shm_name=obj_id,
                dtype=dtype_str,
                shape=shape,
                is_numpy=True
            )
    except ImportError:
        pass

    # Check for array.array or bytearray (Standard library zero-copy buffers)
    import array
    if isinstance(obj, array.array):
        typecode = obj.typecode
        raw_bytes = obj.tobytes()
        size_bytes = len(raw_bytes)
        try:
            shm = shared_memory.SharedMemory(name=obj_id, create=True, size=max(size_bytes, 1))
            shm.buf[:size_bytes] = raw_bytes
            shm.close()
        except Exception:
            pass
        with open(file_path, "wb") as f:
            f.write(raw_bytes)
        return ObjectRef(
            object_id=obj_id,
            size_bytes=size_bytes,
            shm_name=obj_id,
            dtype=f"array:{typecode}",
            shape=(obj.buffer_info()[1],),
            is_numpy=False
        )

    # Generic Python object serialization
    payload = cloudpickle.dumps(obj)
    size_bytes = len(payload)
    try:
        shm = shared_memory.SharedMemory(name=obj_id, create=True, size=max(size_bytes, 1))
        shm.buf[:size_bytes] = payload
        shm.close()
    except Exception:
        pass
    with open(file_path, "wb") as f:
        f.write(payload)

    return ObjectRef(
        object_id=obj_id,
        size_bytes=size_bytes,
        shm_name=obj_id,
        is_numpy=False
    )


def get(ref: Union[ObjectRef, Dict[str, Any], str]) -> Any:
    """
    Retrieves an object from shared memory using its ObjectRef.
    If the object is a NumPy array, returns a zero-copy direct view into shared memory.
    """
    if isinstance(ref, dict):
        ref = ObjectRef.from_dict(ref)
    elif isinstance(ref, str):
        ref = ObjectRef(object_id=ref, size_bytes=0, shm_name=ref)

    raw_bytes = None
    try:
        shm = shared_memory.SharedMemory(name=ref.shm_name)
        if ref.is_numpy:
            import numpy as np
            arr = np.ndarray(ref.shape, dtype=np.dtype(ref.dtype), buffer=shm.buf)
            return arr
        raw_bytes = bytes(shm.buf[:ref.size_bytes])
        shm.close()
    except Exception:
        file_path = os.path.join(SHM_DIR, ref.shm_name)
        if os.path.exists(file_path):
            with open(file_path, "rb") as f:
                raw_bytes = f.read()
        else:
            raise FileNotFoundError(f"Shared memory buffer '{ref.shm_name}' not found.")

    if ref.is_numpy:
        import numpy as np
        return np.frombuffer(raw_bytes, dtype=np.dtype(ref.dtype)).reshape(ref.shape)
    elif ref.dtype and ref.dtype.startswith("array:"):
        import array
        typecode = ref.dtype.split(":")[1]
        a = array.array(typecode)
        a.frombytes(raw_bytes)
        return a
    else:
        return cloudpickle.loads(raw_bytes)


def free(ref: Union[ObjectRef, str]) -> None:
    """Frees shared memory segment allocated for an ObjectRef."""
    if isinstance(ref, ObjectRef):
        ref.release()
    elif isinstance(ref, str):
        try:
            shm = shared_memory.SharedMemory(name=ref)
            shm.close()
            shm.unlink()
        except Exception:
            pass
        fp = os.path.join(SHM_DIR, ref)
        if os.path.exists(fp):
            try:
                os.remove(fp)
            except Exception:
                pass
