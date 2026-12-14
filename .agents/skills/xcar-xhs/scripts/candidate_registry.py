"""全局生产锁内只更新当前任务，退出时合并为兼容旧格式的完整登记。"""
import json
from contextlib import contextmanager

from publication_runtime import atomic_json
from publish_history import locked_history


def _load(path):
    try:
        return json.loads(path.read_bytes())
    except FileNotFoundError:
        return None


def _merge(registry, pending):
    registry['jobs'].update(pending['jobs'])
    registry.setdefault('rejected', {}).update(pending['rejected'])


def read_registry(path):
    """监控和回放也能看到进行中或意外中断的检查点。"""
    registry = _load(path)
    if registry is None:
        registry = {'jobs': {}, 'rejected': {}}
    pending = _load(path.with_suffix('.pending.json'))
    if pending is not None:
        _merge(registry, pending)
    return registry


@contextmanager
def updating_registry(path):
    with locked_history(path.with_suffix('.lock'), create=True):
        pending_path = path.with_suffix('.pending.json')
        registry = read_registry(path)

        def consolidate():
            atomic_json(path, registry, compact=True)
            pending_path.unlink()

        # 进程被强杀时，先落盘上次的唯一增量，防止另一任务覆盖它。
        if pending_path.exists():
            consolidate()
        previous = registry.setdefault('rejected', {}).copy()

        def save(job_id, job):
            changed = {sid: row for sid, row in registry['rejected'].items() if row != previous.get(sid)}
            atomic_json(pending_path, {'jobs': {job_id: job}, 'rejected': changed},
                        compact=True)

        try:
            yield registry, save
        finally:
            # 只合并最后一次成功落盘的快照，异常退出时不能带入未保存的审核结果。
            pending = _load(pending_path)
            if pending is not None:
                registry['rejected'] = previous
                _merge(registry, pending)
                consolidate()
