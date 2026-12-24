"""TUI 共享业务上下文容器（与 CLI 完全共用同一套核心服务）。"""

from __future__ import annotations

from dataclasses import dataclass

from bili.api import BiliApiClient
from bili.audio import AudioService
from bili.auth import AuthManager
from bili.config import AppConfig
from bili.danmaku import DanmakuService
from bili.db import MediaDatabase
from bili.downloader import Downloader
from bili.tagger import TagService


@dataclass(slots=True)
class AppContext:
    """集中持有核心业务服务，便于真实运行与测试 Mock 注入。"""

    config: AppConfig
    db: MediaDatabase
    api: BiliApiClient
    auth: AuthManager
    downloader: Downloader
    audio: AudioService
    danmaku: DanmakuService
    tagger: TagService
    owns_resources: bool = False

    @classmethod
    def create(cls, config: AppConfig) -> AppContext:
        db = MediaDatabase(config.db_path)
        api = BiliApiClient(config.network)
        auth = AuthManager(config, api)
        audio = AudioService(config, db, api)
        danmaku = DanmakuService(config, db, api, auth)
        tagger = TagService(config, db)
        downloader = Downloader(
            config,
            db,
            api,
            auth,
            post_audio_hook=audio.process_from_hook,
            audio_pipeline=audio,
            post_danmaku_hook=lambda bvid, page, cb: danmaku.fetch_current_ass(
                bvid, page=page, on_progress=cb
            ),
        )
        return cls(
            config=config,
            db=db,
            api=api,
            auth=auth,
            downloader=downloader,
            audio=audio,
            danmaku=danmaku,
            tagger=tagger,
            owns_resources=True,
        )

    def close(self) -> None:
        if self.owns_resources:
            self.api.close()
            self.db.close()
