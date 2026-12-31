"""Shared resource authorization / 历史、实时和指令使用同一授权边界。"""
from fastapi import HTTPException

from app.access import Principal


def require_access(principal: Principal, node_id, collector_id=None, tag_id=None, *, write=False):
    if not principal.permits(node_id, collector_id, tag_id, write=write):
        raise HTTPException(403, 'Resource permission denied')


def point_filter(principal: Principal, node_id) -> tuple[str, list[str]]:
    """Produce parameterized SQL; apply this BEFORE LIMIT, never filter a limited page."""
    require_access(principal, node_id)
    if principal.role == 'admin':
        return '1=1', []
    parts, arguments = [], []
    for grant in principal.grants:
        if str(grant.node_id) != str(node_id):
            continue
        if grant.collector_id is None:
            return '1=1', []
        parts.append('(collector_id = ? AND tag_id = ?)')
        arguments.extend([grant.collector_id, grant.tag_id])
    return '(' + ' OR '.join(parts) + ')', arguments


def normalize_filter(collector_id, tag_id):
    if (collector_id is None) != (tag_id is None):
        raise HTTPException(422, 'Supply both device/collector and point/tag identifiers')
    if collector_id is None:
        return None, None
    if any(int(value) > 2**64 - 1 for value in (collector_id, tag_id)):
        raise HTTPException(422, 'Identifiers must fit uint64')
    return str(int(collector_id)), str(int(tag_id))
