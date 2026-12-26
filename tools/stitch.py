# tools/stitch.py
from __future__ import annotations

from ast_compressor import stitch_multi_files
from runtime.state import AgentState
from file_store import LazyFileStore


def _stitch_and_apply(state: AgentState, new_files: dict[str, str]):
    """把 new_files 缝合进 state.files（兼容 dict 和 LazyFileStore），
    并同步增量更新 state.repo_index。返回 state.files 防止误用赋值为 None。"""
    if not new_files:
        return state.files
    stitched = stitch_multi_files(
        state.files, new_files, repo_index=state.repo_index
    )
    if isinstance(state.files, LazyFileStore):
        for k in new_files.keys():
            if k in stitched:
                state.files[k] = stitched[k]
    else:
        state.files = stitched
    if state.repo_index is not None:
        for k in new_files.keys():
            if k in stitched:
                state.repo_index.update_file(k, stitched[k])
    return state.files