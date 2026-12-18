"""Multi-node PyTorch DDP / torchrun environment and command builders for Fereld GPU workers."""
from __future__ import annotations

from typing import Dict, List


def build_ddp_env(
    *,
    node_rank: int,
    nnodes: int,
    master_addr: str,
    master_port: int = 29500,
    nproc_per_node: int = 1,
    nccl_socket_ifname: str = "",
) -> Dict[str, str]:
    """Build validated distributed training environment variables for torchrun / NCCL."""
    if nnodes < 1:
        raise ValueError("nnodes must be >= 1")
    if not 0 <= node_rank < nnodes:
        raise ValueError(f"node_rank ({node_rank}) must be in [0, {nnodes})")
    if nproc_per_node < 1:
        raise ValueError("nproc_per_node must be >= 1")
    if not isinstance(master_addr, str) or not master_addr.strip():
        raise ValueError("master_addr is required")
    if not 1 <= int(master_port) <= 65535:
        raise ValueError("master_port must be between 1 and 65535")

    env = {
        "MASTER_ADDR": master_addr.strip(),
        "MASTER_PORT": str(int(master_port)),
        "NNODES": str(nnodes),
        "NODE_RANK": str(node_rank),
        "NPROC_PER_NODE": str(nproc_per_node),
        "WORLD_SIZE": str(nnodes * nproc_per_node),
        "NCCL_ASYNC_ERROR_HANDLING": "1",
    }
    if nccl_socket_ifname.strip():
        env["NCCL_SOCKET_IFNAME"] = nccl_socket_ifname.strip()
    return env


def torchrun_command(
    entrypoint: str,
    *,
    node_rank: int,
    nnodes: int,
    master_addr: str,
    master_port: int = 29500,
    nproc_per_node: int = 1,
    extra_args: List[str] | None = None,
) -> List[str]:
    """Build a safe argv list for multi-node torchrun execution."""
    if not isinstance(entrypoint, str) or not entrypoint.strip():
        raise ValueError("entrypoint script path is required")
    env = build_ddp_env(
        node_rank=node_rank,
        nnodes=nnodes,
        master_addr=master_addr,
        master_port=master_port,
        nproc_per_node=nproc_per_node,
    )
    cmd = [
        "torchrun",
        f"--nnodes={env['NNODES']}",
        f"--nproc_per_node={env['NPROC_PER_NODE']}",
        f"--node_rank={env['NODE_RANK']}",
        f"--master_addr={env['MASTER_ADDR']}",
        f"--master_port={env['MASTER_PORT']}",
        entrypoint.strip(),
    ]
    if extra_args:
        cmd.extend(str(a) for a in extra_args)
    return cmd
