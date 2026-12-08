"""Owner-scoped mailbox for an interaction worker's live browser page."""
import logging
from dataclasses import dataclass
from secrets import token_hex
from threading import Condition
from time import monotonic
from typing import Callable

from wt_media_agent.storage.publication import JournalConflict

logger = logging.getLogger(__name__)


@dataclass(repr=False)
class _Scene:
    scene_id: str
    token: str
    current: Callable[[], bool]
    deadline: float
    show: bool = False
    resume: bool = False

    def active(self):
        return self.current() and monotonic() < self.deadline


class InteractionHumanScenes:
    def __init__(self):
        self._condition = Condition()
        self._scenes = {}

    def request(self, key, token, scene_id):
        with self._condition:
            scene = self._scenes.get(key)
            if scene is None or scene.token != token or not scene.active():
                raise JournalConflict('original interaction scene is unavailable')
            if scene_id is None:
                if scene.resume:
                    raise JournalConflict('original interaction scene is resuming')
                scene.show = True
            elif scene_id == scene.scene_id:
                scene.resume = True
            else:
                raise JournalConflict('original interaction scene changed')
            self._condition.notify_all()
            return dict(task_id=key[1], item_id=key[2], scene_id=scene.scene_id,
                        status='resume_requested' if scene_id is not None else 'awaiting_human')

    def wait(self, key, token, current, deadline, page):
        scene = _Scene(token_hex(16), token, current, deadline)
        with self._condition:
            self._scenes[key] = scene
        try:
            while not page.is_closed():
                with self._condition:
                    if not scene.active():
                        return False
                    if scene.show:
                        scene.show = False
                    elif scene.resume:
                        return True
                    else:
                        self._condition.wait(min(max(0, deadline - monotonic()), .2))
                        continue
                # Playwright belongs to the worker, including bringing its page forward.
                page.bring_to_front()
        except Exception as error:
            logger.warning('interaction scene presentation ended: error_type=%s', type(error).__name__)
        finally:
            with self._condition:
                del self._scenes[key]
        return False
