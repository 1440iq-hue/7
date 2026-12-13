import asyncio
from collections import deque
from dataclasses import dataclass
import json
import os
from pathlib import Path
import random
import re
import shutil
import time
import urllib.parse
import urllib.request
import discord
from discord import app_commands
from discord.ext import commands
import yt_dlp

DEFAULT_VOLUME = 0.25
MIN_VOLUME = 0.0
MAX_VOLUME = 1.5
VOLUME_STEP = 0.10

ALLOWED_ROLE_IDS: set[int] = {
    1577706621109539058,
    1576560844785975306,
    1576560846937530411,
    1576560849781522515,
    1576560855019954449,
}

BASE_DIR = Path(__file__).resolve().parent
SAVES_FILE = BASE_DIR / "saved_tracks.json"
CONFIG_FILE = BASE_DIR / "player_config.json"
COOKIES_FILE = BASE_DIR / "cookies.txt"
BANNER_CANDIDATES = [
    BASE_DIR / "banner.png",
    BASE_DIR / "banner.jpg",
    BASE_DIR / "banner.jpeg",
    BASE_DIR / "banner.webp",
]

FFMPEG_EXECUTABLE = shutil.which("ffmpeg") or "ffmpeg"
print(f"[ffmpeg] Путь к бинарнику: {shutil.which('ffmpeg') or 'НЕ НАЙДЕН В PATH (пробую ffmpeg)'}")

FFMPEG_BEFORE_OPTIONS = (
    "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5"
)

YTDL_OPTIONS: dict = {
    "format": "bestaudio/best",
    "noplaylist": True,
    "quiet": True,
    "no_warnings": True,
    "default_search": "ytsearch",
    "extractor_args": {
        "youtube": {
            "player_client": ["android", "tv_embedded", "web"],
        }
    },
}

if COOKIES_FILE.exists() and COOKIES_FILE.is_file() and COOKIES_FILE.stat().st_size > 0:
    YTDL_OPTIONS["cookiefile"] = str(COOKIES_FILE)
    print(f"[yt-dlp] Используется cookies.txt: {COOKIES_FILE} ({COOKIES_FILE.stat().st_size} байт)")
else:
    print(f"[yt-dlp] ВНИМАНИЕ: cookies.txt не найден или пуст по пути {COOKIES_FILE}")

ytdl = yt_dlp.YoutubeDL(YTDL_OPTIONS)
sc_ytdl = yt_dlp.YoutubeDL({
    "format": "bestaudio/best",
    "noplaylist": True,
    "quiet": True,
    "no_warnings": True,
    "default_search": "scsearch",
})


def load_token() -> str:
    for env_name in ("BOT_TOKEN", "DISCORD_TOKEN", "TOKEN"):
        val = os.getenv(env_name, "").strip()
        if val:
            return val
    token_file = BASE_DIR / "token.txt"
    if token_file.exists():
        token = token_file.read_text(encoding="utf-8").strip()
        if token:
            return token
    return "ВСТАВЬ_СЮДА_ТОКЕН_БОТА"


def has_allowed_role(member: discord.abc.User | discord.Member | None) -> bool:
    if not isinstance(member, discord.Member):
        return False
    if not ALLOWED_ROLE_IDS:
        return True
    return any(role.id in ALLOWED_ROLE_IDS for role in member.roles)


NO_ROLE_MESSAGE = "У тебя нет нужной роли для управления музыкальным ботом."


def resolve_spotify_query(query: str) -> str:
    """Превращает ссылку на трек Spotify в поисковый запрос."""
    cleaned = query.strip()
    if "open.spotify.com" not in cleaned and "spotify:track:" not in cleaned:
        return cleaned

    track_url = cleaned
    if cleaned.startswith("spotify:track:"):
        track_id = cleaned.split("spotify:track:", 1)[1].split("?", 1)[0]
        track_url = f"https://open.spotify.com/track/{track_id}"

    oembed_url = (
        "https://open.spotify.com/oembed?url="
        + urllib.parse.quote(track_url, safe="")
    )
    try:
        req = urllib.request.Request(
            oembed_url,
            headers={"User-Agent": "Mozilla/5.0"},
        )
        with urllib.request.urlopen(req, timeout=8) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
            title = (payload.get("title") or "").strip()
            if title:
                return title
    except Exception:
        pass

    slug_match = re.search(r"/track/([A-Za-z0-9]+)", track_url)
    if slug_match:
        return f"spotify track {slug_match.group(1)}"
    return cleaned


def _lookup_yt_title_fallback(url: str) -> str | None:
    """Пробует получить название ролика через oEmbed YouTube."""
    if "youtube.com" not in url and "youtu.be" not in url:
        return None
    oembed_url = "https://www.youtube.com/oembed?url=" + urllib.parse.quote(url, safe="")
    try:
        req = urllib.request.Request(oembed_url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=6) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
            title = (payload.get("title") or "").strip()
            author = (payload.get("author_name") or "").strip()
            if title and author:
                return f"{title} {author}"
            if title:
                return title
    except Exception:
        pass
    return None


def format_clock(seconds: int | float | None) -> str:
    if seconds is None:
        return "--:--"
    total = max(0, int(seconds))
    mins, secs = divmod(total, 60)
    hours, mins = divmod(mins, 60)
    if hours:
        return f"{hours}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def build_progress_block(current_sec: float, duration_sec: int | None) -> str:
    if not duration_sec or duration_sec <= 0:
        return f"`LIVE / ∞` 🔵\n{'─' * 22}\n`{format_clock(current_sec)}`"
    clamped = max(0.0, min(float(duration_sec), current_sec))
    ratio = clamped / float(duration_sec)
    pos_idx = int(round(ratio * 18))
    pos_idx = max(0, min(18, pos_idx))
    slider = ("─" * pos_idx) + "🔵" + ("─" * (18 - pos_idx))
    return f"`{format_clock(clamped)} / {format_clock(duration_sec)}`\n{slider}"


def build_audio_filter(speed: float, effect: str) -> str:
    """Формирует цепочку фильтров ffmpeg для скорости, Nightcore и BassBoost."""
    filters: list[str] = []

    if effect == "nightcore":
        rate_mult = 1.25
        filters.append(f"asetrate=48000*{rate_mult},aresample=48000")
    else:
        clamped_speed = max(0.5, min(2.0, round(speed, 2)))
        if abs(clamped_speed - 1.0) > 0.001:
            filters.append(f"atempo={clamped_speed}")

    if effect == "bassboost":
        filters.append("bass=g=12:f=110:w=0.6,dynaudnorm")

    if not filters:
        return ""
    return "-filter:a " + ",".join(filters)


def load_json_dict(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def save_json_dict(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def load_saved_tracks() -> dict[str, list[dict]]:
    raw = load_json_dict(SAVES_FILE)
    return {str(k): v for k, v in raw.items() if isinstance(v, list)}


def save_saved_tracks(data: dict[str, list[dict]]) -> None:
    save_json_dict(SAVES_FILE, data)


def get_banner_path(guild_id: int) -> Path | None:
    cfg = load_json_dict(CONFIG_FILE)
    guild_cfg = cfg.get(str(guild_id), {})
    custom_banner = guild_cfg.get("banner_path")
    if custom_banner:
        p = Path(custom_banner)
        if not p.is_absolute():
            p = BASE_DIR / p
        if p.exists() and p.is_file():
            return p
    for candidate in BANNER_CANDIDATES:
        if candidate.exists() and candidate.is_file():
            return candidate
    return None


def set_guild_banner(guild_id: int, banner_path: str | None) -> None:
    cfg = load_json_dict(CONFIG_FILE)
    guild_cfg = cfg.setdefault(str(guild_id), {})
    guild_cfg["banner_path"] = banner_path
    save_json_dict(CONFIG_FILE, cfg)


def extract_thumbnail_url(data: dict) -> str | None:
    thumb = data.get("thumbnail")
    if isinstance(thumb, str) and thumb.startswith(("http://", "https://")):
        return thumb
    thumbnails = data.get("thumbnails")
    if isinstance(thumbnails, list) and thumbnails:
        for item in reversed(thumbnails):
            if isinstance(item, dict):
                url = item.get("url")
                if isinstance(url, str) and url.startswith(("http://", "https://")):
                    return url
    return None


@dataclass
class Track:
    title: str
    stream_url: str
    webpage_url: str | None
    thumbnail_url: str | None
    duration_sec: int | None
    duration_str: str
    requested_by: str
    query_or_url: str


class GuildMusicPlayer:
    def __init__(self, bot: commands.Bot, guild_id: int) -> None:
        self.bot = bot
        self.guild_id = guild_id
        self.queue: deque[Track] = deque()
        self.history: list[Track] = []
        self.current: Track | None = None
        self.last_track: Track | None = None
        self.voice_client: discord.VoiceClient | None = None
        self.volume: float = DEFAULT_VOLUME
        self.speed: float = 1.0
        self.effect: str = "normal"
        self.effect_label: str = "Обычный"
        self.repeat_mode: str = "off"
        self.panel_message: discord.Message | None = None
        self.suppress_next_after: bool = False
        self.track_started_at: float = 0.0
        self.start_offset_sec: float = 0.0
        self._ticker_task: asyncio.Task | None = None

    def effective_speed_multiplier(self) -> float:
        if self.effect == "nightcore":
            return 1.25
        return self.speed

    def get_elapsed_media_sec(self) -> float:
        if self.current is None:
            return 0.0
        vc = self.voice_client
        mult = self.effective_speed_multiplier()
        if vc and vc.is_playing():
            elapsed_real = max(0.0, time.monotonic() - self.track_started_at)
        else:
            elapsed_real = 0.0
        pos = self.start_offset_sec + (elapsed_real * mult)
        if self.current.duration_sec and self.current.duration_sec > 0:
            return min(float(self.current.duration_sec), pos)
        return pos

    def _get_transformer(self) -> discord.PCMVolumeTransformer | None:
        if self.voice_client and isinstance(self.voice_client.source, discord.PCMVolumeTransformer):
            return self.voice_client.source
        return None

    def set_volume(self, new_volume: float) -> float:
        clamped = max(MIN_VOLUME, min(MAX_VOLUME, round(new_volume, 2)))
        self.volume = clamped
        transformer = self._get_transformer()
        if transformer is not None:
            transformer.volume = clamped
        return clamped

    def _make_ffmpeg_source(
        self, stream_url: str, speed: float, effect: str, seek_sec: float = 0.0
    ) -> discord.PCMVolumeTransformer:
        before_parts = [FFMPEG_BEFORE_OPTIONS]
        if seek_sec > 0.5:
            before_parts.append(f"-ss {seek_sec:.1f}")
        before_opts = " ".join(before_parts)

        filter_opts = build_audio_filter(speed=speed, effect=effect)
        ffmpeg_opts = f"-vn {filter_opts}".strip()

        ffmpeg_source = discord.FFmpegPCMAudio(
            stream_url,
            executable=FFMPEG_EXECUTABLE,
            before_options=before_opts,
            options=ffmpeg_opts,
        )
        return discord.PCMVolumeTransformer(ffmpeg_source, volume=self.volume)

    async def _attach_fresh_stream(self, track: Track) -> Track:
        try:
            refreshed = await fetch_track(
                track.query_or_url,
                requested_by=track.requested_by,
                loop=self.bot.loop,
            )
            refreshed.requested_by = track.requested_by
            return refreshed
        except Exception as exc:
            print(f"[Guild {self.guild_id}] Не удалось обновить поток: {exc}")
            return track

    async def apply_speed_or_effect(
        self, speed: float | None = None, effect: str | None = None, label: str | None = None
    ) -> None:
        old_mult = self.effective_speed_multiplier()
        if speed is not None:
            self.speed = max(0.5, min(2.0, round(speed, 2)))
        if effect is not None:
            self.effect = effect
        if label is not None:
            self.effect_label = label

        new_mult = self.effective_speed_multiplier()
        vc = self.voice_client
        if vc and self.current and (vc.is_playing() or vc.is_paused()):
            elapsed_real = max(0.0, time.monotonic() - self.track_started_at)
            current_pos = self.start_offset_sec + (elapsed_real * old_mult)
            self.start_offset_sec = current_pos
            self.track_started_at = time.monotonic()

            fresh = await self._attach_fresh_stream(self.current)
            self.current = fresh
            new_source = self._make_ffmpeg_source(
                fresh.stream_url,
                speed=self.speed,
                effect=self.effect,
                seek_sec=current_pos if new_mult > 0 else 0.0,
            )

            self.suppress_next_after = True
            vc.stop()
            await asyncio.sleep(0.08)
            if vc.is_connected():
                vc.play(new_source, after=self._make_after_callback())
            self.suppress_next_after = False

    def _make_after_callback(self):
        def after_playback(error: Exception | None) -> None:
            if self.suppress_next_after:
                return
            if error:
                print(f"[Guild {self.guild_id}] Ошибка воспроизведения (after): {error!r}")
            fut = asyncio.run_coroutine_threadsafe(self._on_track_finished(), self.bot.loop)
            try:
                fut.result()
            except Exception as exc:
                print(f"[Guild {self.guild_id}] Ошибка перехода к следующему треку: {exc}")
        return after_playback

    async def _on_track_finished(self) -> None:
        if self.current:
            finished = self.current
            if self.repeat_mode == "one":
                self.queue.appendleft(finished)
            elif self.repeat_mode == "queue":
                self.queue.append(finished)
            self.history.append(finished)
        await self.play_next()

    def build_embed(
        self,
        guild_id: int,
        user_id: int | None = None,
        status_note: str | None = None,
        banner_name: str | None = None,
    ) -> discord.Embed:
        vc = self.voice_client
        is_active = bool(vc and (vc.is_playing() or vc.is_paused()))
        color = discord.Color.from_rgb(88, 101, 242) if is_active else discord.Color.from_rgb(47, 49, 54)

        embed = discord.Embed(title="🎵 ▶️ Играет | Клановый Плеер", color=color)
        active_track = self.current or self.last_track

        if self.current:
            title_link = (
                f"[{self.current.title}]({self.current.webpage_url})"
                if self.current.webpage_url
                else f"**{self.current.title}**"
            )
            prog_block = build_progress_block(self.get_elapsed_media_sec(), self.current.duration_sec)
            embed.description = f"**{title_link}**\n\n**Прогресс**\n{prog_block}"
            embed.add_field(name="👤 Заказал", value=self.current.requested_by, inline=True)
        else:
            embed.description = (
                "**Остановлено**\n\n**Прогресс**\n"
                f"{build_progress_block(0.0, active_track.duration_sec if active_track else None)}"
            )
            embed.add_field(
                name="👤 Заказал",
                value=active_track.requested_by if active_track else "—",
                inline=True,
            )

        if active_track and active_track.thumbnail_url:
            embed.set_thumbnail(url=active_track.thumbnail_url)

        vol_pct = int(round(self.volume * 100))
        embed.add_field(name="🔊 Громкость", value=f"{vol_pct}%", inline=True)

        repeat_map = {"off": "Выкл", "one": "Трек", "queue": "Очередь"}
        embed.add_field(name="🔁 Повтор", value=repeat_map.get(self.repeat_mode, "Выкл"), inline=True)

        embed.add_field(name="⚡ Эффекты", value=self.effect_label, inline=True)

        saves = load_saved_tracks()
        saved_count = len(saves.get(str(user_id), [])) if user_id is not None else sum(len(v) for v in saves.values())
        embed.add_field(name="💾 Сохранёнки", value=f"{saved_count} трек(ов)", inline=True)

        if self.queue:
            q_preview = "\n".join(
                f"`{i}.` {t.title} (`{t.duration_str}`)"
                for i, t in enumerate(list(self.queue)[:3], start=1)
            )
            embed.add_field(name=f"📜 Очередь ({len(self.queue)})", value=q_preview, inline=False)

        if banner_name:
            embed.set_image(url=f"attachment://{banner_name}")

        footer = status_note or "YouTube · Spotify · SoundCloud | Сохраняй РП-треки и включай их в один клик"
        embed.set_footer(text=footer)
        return embed

    def _build_panel_payload(
        self, user_id: int | None = None, status_note: str | None = None
    ) -> tuple[discord.Embed, discord.File | None]:
        banner = get_banner_path(self.guild_id)
        if banner is not None:
            file = discord.File(str(banner), filename=banner.name)
            embed = self.build_embed(
                guild_id=self.guild_id,
                user_id=user_id,
                status_note=status_note,
                banner_name=banner.name,
            )
            return embed, file
        return self.build_embed(guild_id=self.guild_id, user_id=user_id, status_note=status_note, banner_name=None), None

    async def refresh_panel(self, status_note: str | None = None, user_id: int | None = None) -> None:
        if self.panel_message is None:
            return
        view = PlayerMainView(self)
        embed, file = self._build_panel_payload(user_id=user_id, status_note=status_note)
        try:
            if file is not None:
                await self.panel_message.edit(embed=embed, attachments=[file], view=view)
            else:
                await self.panel_message.edit(embed=embed, attachments=[], view=view)
        except discord.HTTPException:
            pass

    def _ensure_ticker(self) -> None:
        if self._ticker_task is None or self._ticker_task.done():
            self._ticker_task = self.bot.loop.create_task(self._progress_loop())

    async def _progress_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(5)
                vc = self.voice_client
                if self.panel_message is None or self.current is None:
                    break
                if vc is None or not vc.is_connected():
                    break
                if vc.is_playing():
                    await self.refresh_panel()
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            print(f"[Guild {self.guild_id}] Ошибка цикла прогресса: {exc}")

    async def play_next(self) -> None:
        if self.voice_client is None or not self.voice_client.is_connected():
            self.current = None
            await self.refresh_panel("Бот не подключён к голосовому каналу.")
            return

        if not self.queue:
            self.current = None
            await self.refresh_panel("Очередь завершена.")
            return

        queued_track = self.queue.popleft()
        fresh_track = await self._attach_fresh_stream(queued_track)

        if self.voice_client is None or not self.voice_client.is_connected():
            self.current = None
            await self.refresh_panel("Голосовое соединение прервано.")
            return

        self.current = fresh_track
        self.last_track = fresh_track
        self.start_offset_sec = 0.0
        self.track_started_at = time.monotonic()

        print(
            f"[PLAY] Guild={self.guild_id} | Track={fresh_track.title} | "
            f"connected={self.voice_client.is_connected()} | url={fresh_track.stream_url[:90]}"
        )

        try:
            volume_source = self._make_ffmpeg_source(
                fresh_track.stream_url,
                speed=self.speed,
                effect=self.effect,
                seek_sec=0.0,
            )
            self.voice_client.play(volume_source, after=self._make_after_callback())
        except Exception as exc:
            print(f"[Guild {self.guild_id}] Не удалось запустить поток: {exc!r}")
            self.current = None
            await self.refresh_panel(f"Ошибка запуска потока: {exc}")
            return

        await asyncio.sleep(0.25)
        print(
            f"[PLAY-STATE] Guild={self.guild_id} | is_playing={self.voice_client.is_playing()} | "
            f"is_paused={self.voice_client.is_paused()}"
        )

        self._ensure_ticker()
        await self.refresh_panel()

    async def stop_playback(self, clear_queue: bool = True) -> None:
        if clear_queue:
            self.queue.clear()
        if self.current:
            self.last_track = self.current
        self.current = None
        self.start_offset_sec = 0.0
        if self.voice_client and (self.voice_client.is_playing() or self.voice_client.is_paused()):
            self.suppress_next_after = True
            self.voice_client.stop()
            await asyncio.sleep(0.08)
            self.suppress_next_after = False
        await self.refresh_panel("Воспроизведение остановлено.")


class SavedTracksManageView(discord.ui.View):
    """Меню сохранённых треков: быстрый запуск и удаление выбранного трека."""

    def __init__(self, player: GuildMusicPlayer, user_id: str, items: list[dict]) -> None:
        super().__init__(timeout=120)
        self.player = player
        self.user_id = user_id
        self.items = items
        self.selected_index: int = 0

        options = [
            discord.SelectOption(
                label=f"{i + 1}. {item['title'][:80]}",
                description=f"Длительность: {item.get('duration_str', '--:--')}",
                value=str(i),
            )
            for i, item in enumerate(items[:25])
        ]
        self.track_select = discord.ui.Select(
            placeholder="Выбери сохранённый трек...",
            options=options,
            row=0,
        )
        self.track_select.callback = self.on_select_track
        self.add_item(self.track_select)

    async def _check_access(self, interaction: discord.Interaction) -> bool:
        if not has_allowed_role(interaction.user):
            await interaction.response.send_message(NO_ROLE_MESSAGE, ephemeral=True)
            return False
        return True

    async def on_select_track(self, interaction: discord.Interaction) -> None:
        if not await self._check_access(interaction):
            return
        self.selected_index = int(self.track_select.values[0])
        chosen = self.items[self.selected_index]
        await interaction.response.send_message(
            f"Выбран трек **#{self.selected_index + 1}**: `{chosen['title']}`. Нажми **Включить** или **Удалить**.",
            ephemeral=True,
        )

    @discord.ui.button(label="▶ Включить", style=discord.ButtonStyle.success, row=1)
    async def play_selected_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await self._check_access(interaction):
            return
        if not interaction.guild or not isinstance(interaction.user, discord.Member) or not interaction.channel:
            await interaction.response.send_message("Доступно только на сервере.", ephemeral=True)
            return
        if not self.items or self.selected_index >= len(self.items):
            await interaction.response.send_message("Список сохранёнок пуст.", ephemeral=True)
            return
        target = self.items[self.selected_index]
        try:
            await interaction.response.defer(ephemeral=True)
        except discord.NotFound:
            return
        msg = await enqueue_and_start(
            guild=interaction.guild,
            channel_for_panel=interaction.channel,
            member=interaction.user,
            guild_voice_client=interaction.guild.voice_client,
            query=target["query_or_url"],
        )
        await interaction.followup.send(msg, ephemeral=True)

    @discord.ui.button(label="🗑 Удалить", style=discord.ButtonStyle.danger, row=1)
    async def delete_selected_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await self._check_access(interaction):
            return
        saves = load_saved_tracks()
        user_list = saves.get(self.user_id, [])
        if not user_list or self.selected_index >= len(user_list):
            await interaction.response.send_message("Нечего удалять.", ephemeral=True)
            return
        removed = user_list.pop(self.selected_index)
        save_saved_tracks(saves)
        await self.player.refresh_panel(user_id=interaction.user.id)
        await interaction.response.send_message(f"Удалено из сохранёнок: **{removed['title']}**.", ephemeral=True)


class SpeedAndEffectsSelect(discord.ui.Select):
    def __init__(self, player: GuildMusicPlayer) -> None:
        self.player = player
        options = [
            discord.SelectOption(label="0.75x — Замедлить (Slowed)", value="speed_0.75", emoji="🐢"),
            discord.SelectOption(label="1.0x — Обычная скорость", value="speed_1.0", emoji="▶️"),
            discord.SelectOption(label="1.25x — Ускорить", value="speed_1.25", emoji="⚡"),
            discord.SelectOption(label="1.5x — Быстро", value="speed_1.5", emoji="🚀"),
            discord.SelectOption(label="Nightcore (Ускорение + питч)", value="eff_nightcore", emoji="✨"),
            discord.SelectOption(label="BassBoost (Вкл / Выкл)", value="eff_bassboost", emoji="🔊"),
        ]
        super().__init__(
            placeholder="🎚 Выбрать скорость или аудио-эффект...",
            min_values=1,
            max_values=1,
            options=options,
            row=0,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if not has_allowed_role(interaction.user):
            await interaction.response.send_message(NO_ROLE_MESSAGE, ephemeral=True)
            return

        choice = self.values[0]
        try:
            await interaction.response.defer()
        except discord.NotFound:
            return
        self.player.panel_message = interaction.message

        if choice == "speed_0.75":
            await self.player.apply_speed_or_effect(speed=0.75, effect="normal", label="0.75x (Slowed)")
        elif choice == "speed_1.0":
            await self.player.apply_speed_or_effect(speed=1.0, effect="normal", label="Обычный (1.0x)")
        elif choice == "speed_1.25":
            await self.player.apply_speed_or_effect(speed=1.25, effect="normal", label="1.25x")
        elif choice == "speed_1.5":
            await self.player.apply_speed_or_effect(speed=1.5, effect="normal", label="1.5x")
        elif choice == "eff_nightcore":
            await self.player.apply_speed_or_effect(speed=1.25, effect="nightcore", label="Nightcore")
        elif choice == "eff_bassboost":
            if self.player.effect == "bassboost":
                await self.player.apply_speed_or_effect(effect="normal", label=f"Обычный ({self.player.speed:.2f}x)")
            else:
                await self.player.apply_speed_or_effect(effect="bassboost", label="BassBoost")

        await self.player.refresh_panel(
            status_note=f"Применён режим: {self.player.effect_label}",
            user_id=interaction.user.id,
        )


class PlayerMainView(discord.ui.View):
    def __init__(self, player: GuildMusicPlayer) -> None:
        super().__init__(timeout=None)
        self.player = player
        self.add_item(SpeedAndEffectsSelect(player))

    async def _ensure_access_and_voice(self, interaction: discord.Interaction, require_voice: bool = True) -> bool:
        if not has_allowed_role(interaction.user):
            await interaction.response.send_message(NO_ROLE_MESSAGE, ephemeral=True)
            return False
        if not require_voice:
            return True
        user_channel = getattr(interaction.user.voice, "channel", None)
        bot_channel = getattr(self.player.voice_client, "channel", None)
        if user_channel is None:
            await interaction.response.send_message("Зайди в голосовой канал.", ephemeral=True)
            return False
        if bot_channel and user_channel != bot_channel:
            await interaction.response.send_message("Нужно быть в том же голосовом канале, что и бот.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Назад", style=discord.ButtonStyle.secondary, emoji="⏮️", row=1)
    async def prev_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await self._ensure_access_and_voice(interaction):
            return
        if not self.player.history:
            await interaction.response.send_message("История треков пуста.", ephemeral=True)
            return
        try:
            await interaction.response.defer()
        except discord.NotFound:
            return
        self.player.panel_message = interaction.message
        prev_track = self.player.history.pop()
        if self.player.current:
            self.player.queue.appendleft(self.player.current)
        self.player.queue.appendleft(prev_track)
        vc = self.player.voice_client
        if vc and (vc.is_playing() or vc.is_paused()):
            vc.stop()
        else:
            await self.player.play_next()

    @discord.ui.button(label="Пауза/Пуск", style=discord.ButtonStyle.primary, emoji="⏯️", row=1)
    async def pause_resume_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await self._ensure_access_and_voice(interaction):
            return
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            return
        self.player.panel_message = interaction.message
        vc = self.player.voice_client

        if vc and vc.is_paused():
            vc.resume()
            self.player.track_started_at = time.monotonic()
            try:
                await interaction.response.defer()
            except discord.NotFound:
                return
            await self.player.refresh_panel("Воспроизведение продолжено.", user_id=interaction.user.id)
            return

        if vc and vc.is_playing():
            mult = self.player.effective_speed_multiplier()
            elapsed = max(0.0, time.monotonic() - self.player.track_started_at)
            self.player.start_offset_sec += elapsed * mult
            vc.pause()
            try:
                await interaction.response.defer()
            except discord.NotFound:
                return
            await self.player.refresh_panel("Пауза.", user_id=interaction.user.id)
            return

        try:
            await interaction.response.defer()
        except discord.NotFound:
            return
        vc_conn, err = await connect_to_user_voice(interaction.user, interaction.guild.voice_client, self.player)
        if err or vc_conn is None:
            await interaction.followup.send(err or "Ошибка подключения к каналу.", ephemeral=True)
            return
        if not self.player.queue:
            if self.player.last_track:
                self.player.queue.append(self.player.last_track)
            else:
                saves = load_saved_tracks()
                user_list = saves.get(str(interaction.user.id), [])
                if not user_list:
                    await interaction.followup.send("Очередь и сохранёнки пусты. Используй `/play`.", ephemeral=True)
                    return
                track = await fetch_track(user_list[0]["query_or_url"], interaction.user.display_name, self.player.bot.loop)
                self.player.queue.append(track)
        await self.player.play_next()

    @discord.ui.button(label="Дальше", style=discord.ButtonStyle.secondary, emoji="⏭️", row=1)
    async def next_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await self._ensure_access_and_voice(interaction):
            return
        vc = self.player.voice_client
        if vc and (vc.is_playing() or vc.is_paused()):
            self.player.panel_message = interaction.message
            try:
                await interaction.response.defer()
            except discord.NotFound:
                return
            vc.stop()
        elif self.player.queue:
            self.player.panel_message = interaction.message
            try:
                await interaction.response.defer()
            except discord.NotFound:
                return
            await self.player.play_next()
        else:
            await interaction.response.send_message("Нет активного трека и треков в очереди.", ephemeral=True)

    @discord.ui.button(label="Повтор", style=discord.ButtonStyle.secondary, emoji="🔁", row=2)
    async def repeat_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await self._ensure_access_and_voice(interaction, require_voice=False):
            return
        order = ["off", "one", "queue"]
        idx = order.index(self.player.repeat_mode) if self.player.repeat_mode in order else 0
        self.player.repeat_mode = order[(idx + 1) % len(order)]
        self.player.panel_message = interaction.message
        try:
            await interaction.response.defer()
        except discord.NotFound:
            return
        await self.player.refresh_panel(f"Режим повтора: {self.player.repeat_mode}", user_id=interaction.user.id)

    @discord.ui.button(label="Громче (+10%)", style=discord.ButtonStyle.secondary, emoji="🔊", row=2)
    async def vol_up_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await self._ensure_access_and_voice(interaction, require_voice=False):
            return
        new_vol = self.player.set_volume(self.player.volume + VOLUME_STEP)
        self.player.panel_message = interaction.message
        try:
            await interaction.response.defer()
        except discord.NotFound:
            return
        await self.player.refresh_panel(
            f"Громкость: {int(round(new_vol * 100))}%",
            user_id=interaction.user.id,
        )

    @discord.ui.button(label="Тише (-10%)", style=discord.ButtonStyle.secondary, emoji="🔉", row=2)
    async def vol_down_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await self._ensure_access_and_voice(interaction, require_voice=False):
            return
        new_vol = self.player.set_volume(self.player.volume - VOLUME_STEP)
        self.player.panel_message = interaction.message
        try:
            await interaction.response.defer()
        except discord.NotFound:
            return
        await self.player.refresh_panel(
            f"Громкость: {int(round(new_vol * 100))}%",
            user_id=interaction.user.id,
        )

    @discord.ui.button(label="Сохранить", style=discord.ButtonStyle.success, emoji="💾", row=3)
    async def save_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await self._ensure_access_and_voice(interaction, require_voice=False):
            return
        target = self.player.current or self.player.last_track
        if not target:
            await interaction.response.send_message("Нет трека для сохранения.", ephemeral=True)
            return
        user_id = str(interaction.user.id)
        saves = load_saved_tracks()
        user_list = saves.setdefault(user_id, [])
        if any(item.get("query_or_url") == target.query_or_url for item in user_list):
            await interaction.response.send_message(f"**{target.title}** уже в сохранёнках.", ephemeral=True)
            return
        user_list.append({
            "title": target.title,
            "duration_str": target.duration_str,
            "query_or_url": target.query_or_url,
        })
        save_saved_tracks(saves)
        self.player.panel_message = interaction.message
        await self.player.refresh_panel(f"Сохранено: {target.title}", user_id=interaction.user.id)
        await interaction.response.send_message(f"Сохранено (#{len(user_list)}): **{target.title}**.", ephemeral=True)

    @discord.ui.button(label="Сохранёнки", style=discord.ButtonStyle.secondary, emoji="📂", row=3)
    async def saved_menu_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await self._ensure_access_and_voice(interaction, require_voice=False):
            return
        user_id = str(interaction.user.id)
        saves = load_saved_tracks()
        user_list = saves.get(user_id, [])
        if not user_list:
            await interaction.response.send_message("У тебя пока нет сохранённых треков.", ephemeral=True)
            return
        view = SavedTracksManageView(self.player, user_id=user_id, items=user_list)
        await interaction.response.send_message(
            "Выбери трек из списка для запуска или удаления:",
            view=view,
            ephemeral=True,
        )

    @discord.ui.button(label="Мешать", style=discord.ButtonStyle.secondary, emoji="🔀", row=4)
    async def shuffle_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await self._ensure_access_and_voice(interaction, require_voice=False):
            return
        if len(self.player.queue) < 2:
            await interaction.response.send_message("В очереди меньше 2 треков.", ephemeral=True)
            return
        items = list(self.player.queue)
        random.shuffle(items)
        self.player.queue = deque(items)
        self.player.panel_message = interaction.message
        try:
            await interaction.response.defer()
        except discord.NotFound:
            return
        await self.player.refresh_panel("Очередь перемешана.", user_id=interaction.user.id)

    @discord.ui.button(label="Очередь", style=discord.ButtonStyle.secondary, emoji="📜", row=4)
    async def queue_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await self._ensure_access_and_voice(interaction, require_voice=False):
            return
        if not self.player.queue:
            await interaction.response.send_message("Очередь сейчас пуста.", ephemeral=True)
            return
        lines = [f"`{i}.` {t.title} (`{t.duration_str}`)" for i, t in enumerate(list(self.player.queue)[:20], start=1)]
        await interaction.response.send_message("\n".join(lines), ephemeral=True)

    @discord.ui.button(label="Стоп", style=discord.ButtonStyle.danger, emoji="⏹️", row=4)
    async def stop_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await self._ensure_access_and_voice(interaction):
            return
        self.player.panel_message = interaction.message
        try:
            await interaction.response.defer()
        except discord.NotFound:
            return
        await self.player.stop_playback(clear_queue=True)
        if self.player.voice_client and self.player.voice_client.is_connected():
            await self.player.voice_client.disconnect()


def _extract_from_extractor(extractor: yt_dlp.YoutubeDL, search_query: str) -> dict:
    data = extractor.extract_info(search_query, download=False)
    if "entries" in data:
        entries = [entry for entry in data["entries"] if entry]
        if not entries:
            raise RuntimeError("Ничего не найдено по запросу.")
        return entries[0]
    return data


def _extract_soundcloud_fallback(query: str, search_query: str) -> dict | None:
    fallback_title = _lookup_yt_title_fallback(query)
    sc_query = fallback_title or re.sub(r"^(ytsearch|scsearch):", "", search_query).strip()
    if not sc_query:
        return None
    try:
        return _extract_from_extractor(sc_ytdl, f"scsearch:{sc_query}")
    except Exception:
        return None


async def fetch_track(query: str, requested_by: str, loop: asyncio.AbstractEventLoop) -> Track:
    resolved_text = await loop.run_in_executor(None, lambda: resolve_spotify_query(query))
    is_url = resolved_text.startswith(("http://", "https://"))
    search_query = resolved_text if is_url or resolved_text.startswith(("ytsearch:", "scsearch:")) else f"ytsearch:{resolved_text}"

    data: dict | None = None
    if is_url and ("soundcloud.com" in resolved_text or "snd.sc" in resolved_text):
        data = await loop.run_in_executor(None, lambda: _extract_from_extractor(sc_ytdl, resolved_text))
    else:
        try:
            data = await loop.run_in_executor(None, lambda: _extract_from_extractor(ytdl, search_query))
        except Exception as exc:
            sc_data = await loop.run_in_executor(None, lambda: _extract_soundcloud_fallback(query, search_query))
            if sc_data is not None:
                data = sc_data
            else:
                raise exc

    stream_url = data.get("url")
    if not stream_url:
        raise RuntimeError("Не удалось получить прямой аудиопоток.")

    raw_duration = data.get("duration")
    duration_sec = int(raw_duration) if isinstance(raw_duration, (int, float)) and raw_duration > 0 else None
    duration_str = format_clock(duration_sec) if duration_sec else "LIVE / ∞"
    webpage_url = data.get("webpage_url")
    thumbnail_url = extract_thumbnail_url(data)

    return Track(
        title=data.get("title") or query,
        stream_url=stream_url,
        webpage_url=webpage_url,
        thumbnail_url=thumbnail_url,
        duration_sec=duration_sec,
        duration_str=duration_str,
        requested_by=requested_by,
        query_or_url=webpage_url or search_query,
    )


intents = discord.Intents.default()
intents.voice_states = True
intents.message_content = True

bot = commands.Bot(command_prefix="!", intents=intents)
players: dict[int, GuildMusicPlayer] = {}


def get_player(guild_id: int) -> GuildMusicPlayer:
    player = players.get(guild_id)
    if player is None:
        player = GuildMusicPlayer(bot=bot, guild_id=guild_id)
        players[guild_id] = player
    return player


async def connect_to_user_voice(
    member: discord.Member,
    guild_voice_client: discord.VoiceClient | None,
    player: GuildMusicPlayer,
) -> tuple[discord.VoiceClient | None, str | None]:
    if not member.voice or not member.voice.channel:
        return None, "Сначала зайди в голосовой канал."

    target_channel = member.voice.channel
    guild = target_channel.guild
    vc = guild_voice_client or (guild.voice_client if guild else None)

    try:
        if vc is not None:
            if vc.is_connected():
                if vc.channel != target_channel:
                    await vc.move_to(target_channel)
            else:
                await vc.disconnect(force=True)
                vc = await target_channel.connect(reconnect=True)
        else:
            vc = await target_channel.connect(reconnect=True)
    except discord.ClientException as exc:
        if "Already connected" in str(exc) and guild:
            vc = guild.voice_client
            if vc and vc.is_connected() and vc.channel != target_channel:
                await vc.move_to(target_channel)
        else:
            return None, f"Ошибка голосового подключения: {exc}"
    except Exception as exc:
        return None, f"Не удалось подключиться к голосовому каналу: {exc}"

    player.voice_client = vc
    return vc, None


async def send_fresh_panel(
    player: GuildMusicPlayer,
    channel: discord.abc.Messageable,
    user_id: int | None = None,
    status_note: str | None = None,
) -> None:
    if player.panel_message is not None:
        try:
            await player.panel_message.delete()
        except discord.HTTPException:
            pass
    embed, file = player._build_panel_payload(user_id=user_id, status_note=status_note)
    view = PlayerMainView(player)
    if file is not None:
        player.panel_message = await channel.send(embed=embed, file=file, view=view)
    else:
        player.panel_message = await channel.send(embed=embed, view=view)


async def enqueue_and_start(
    guild: discord.Guild,
    channel_for_panel: discord.abc.Messageable,
    member: discord.Member,
    guild_voice_client: discord.VoiceClient | None,
    query: str,
) -> str:
    player = get_player(guild.id)
    vc, err = await connect_to_user_voice(member, guild_voice_client, player)
    if err or vc is None:
        return err or "Не удалось подключиться к голосовому каналу."

    track = await fetch_track(query, requested_by=member.display_name, loop=bot.loop)
    player.queue.append(track)

    panel_needs_new = (
        player.panel_message is None
        or getattr(player.panel_message.channel, "id", None) != getattr(channel_for_panel, "id", None)
        or get_banner_path(guild.id) is not None
    )

    if panel_needs_new:
        await send_fresh_panel(
            player=player,
            channel=channel_for_panel,
            user_id=member.id,
            status_note=f"Добавлено: {track.title}",
        )
    else:
        await player.refresh_panel(status_note=f"Добавлено: {track.title}", user_id=member.id)

    if vc.is_connected() and not vc.is_playing() and not vc.is_paused():
        await player.play_next()
        return f"Запущен трек: **{track.title}**"

    return f"Добавлено в очередь (#{len(player.queue)}): **{track.title}**"


@bot.check
async def global_prefix_role_check(ctx: commands.Context) -> bool:
    if ctx.guild is None:
        return False
    if not has_allowed_role(ctx.author):
        await ctx.send(NO_ROLE_MESSAGE)
        return False
    return True


@bot.event
async def on_ready() -> None:
    try:
        synced = await bot.tree.sync()
        print(f"Синхронизировано слэш-команд: {len(synced)}")
    except Exception as exc:
        print(f"Ошибка синхронизации слэш-команд: {exc}")
    print(f"Бот запущен как {bot.user} (ID: {bot.user.id})")


# --- СЛЭШ-КОМАНДЫ ---

@bot.tree.command(name="play", description="Включить трек или добавить в очередь (YouTube, Spotify, SoundCloud)")
@app_commands.describe(query="Название трека или ссылка")
async def slash_play(interaction: discord.Interaction, query: str) -> None:
    if not has_allowed_role(interaction.user):
        await interaction.response.send_message(NO_ROLE_MESSAGE, ephemeral=True)
        return
    if not interaction.guild or not isinstance(interaction.user, discord.Member) or not interaction.channel:
        await interaction.response.send_message("Команда работает только на сервере.", ephemeral=True)
        return
    try:
        await interaction.response.defer()
    except discord.NotFound:
        return
    try:
        msg = await enqueue_and_start(
            guild=interaction.guild,
            channel_for_panel=interaction.channel,
            member=interaction.user,
            guild_voice_client=interaction.guild.voice_client,
            query=query,
        )
        await interaction.followup.send(msg)
    except Exception as exc:
        try:
            await interaction.followup.send(f"Ошибка при получении трека: {exc}")
        except discord.NotFound:
            pass


@bot.tree.command(name="setbanner", description="Установить баннер с компьютера (например: banner.png)")
@app_commands.describe(path="Имя файла в папке бота или путь к картинке на ПК")
async def slash_setbanner(interaction: discord.Interaction, path: str) -> None:
    if not has_allowed_role(interaction.user):
        await interaction.response.send_message(NO_ROLE_MESSAGE, ephemeral=True)
        return
    if not interaction.guild:
        await interaction.response.send_message("Команда работает только на сервере.", ephemeral=True)
        return
    p = Path(path)
    if not p.is_absolute():
        p = BASE_DIR / p
    if not p.exists() or not p.is_file():
        await interaction.response.send_message(f"Файл не найден: `{path}`", ephemeral=True)
        return
    set_guild_banner(interaction.guild.id, path)
    player = get_player(interaction.guild.id)
    if interaction.channel:
        await send_fresh_panel(player, interaction.channel, user_id=interaction.user.id, status_note=f"Баннер: {p.name}")
    await interaction.response.send_message(f"Баннер установлен: `{p.name}`.", ephemeral=True)


@bot.tree.command(name="clearbanner", description="Убрать баннер с панели плеера")
async def slash_clearbanner(interaction: discord.Interaction) -> None:
    if not has_allowed_role(interaction.user):
        await interaction.response.send_message(NO_ROLE_MESSAGE, ephemeral=True)
        return
    if not interaction.guild:
        await interaction.response.send_message("Команда работает только на сервере.", ephemeral=True)
        return
    set_guild_banner(interaction.guild.id, None)
    player = get_player(interaction.guild.id)
    await player.refresh_panel("Баннер отключён.", user_id=interaction.user.id)
    await interaction.response.send_message("Баннер отключён.", ephemeral=True)


@bot.tree.command(name="volume", description="Установить громкость в процентах (0 - 150)")
@app_commands.describe(percent="Громкость в процентах, например 25")
async def slash_volume(interaction: discord.Interaction, percent: int) -> None:
    if not has_allowed_role(interaction.user):
        await interaction.response.send_message(NO_ROLE_MESSAGE, ephemeral=True)
        return
    if not interaction.guild:
        await interaction.response.send_message("Команда работает только на сервере.", ephemeral=True)
        return
    player = get_player(interaction.guild.id)
    new_vol = player.set_volume(percent / 100.0)
    await player.refresh_panel(user_id=interaction.user.id)
    await interaction.response.send_message(f"Громкость установлена на **{int(round(new_vol * 100))}%**.")


@bot.tree.command(name="save", description="Сохранить текущий трек в сохранёнки")
async def slash_save(interaction: discord.Interaction) -> None:
    if not has_allowed_role(interaction.user):
        await interaction.response.send_message(NO_ROLE_MESSAGE, ephemeral=True)
        return
    if not interaction.guild:
        await interaction.response.send_message("Команда работает только на сервере.", ephemeral=True)
        return
    player = get_player(interaction.guild.id)
    target = player.current or player.last_track
    if not target:
        await interaction.response.send_message("Нет трека для сохранения.", ephemeral=True)
        return
    user_id = str(interaction.user.id)
    saves = load_saved_tracks()
    user_list = saves.setdefault(user_id, [])
    if any(item.get("query_or_url") == target.query_or_url for item in user_list):
        await interaction.response.send_message(f"**{target.title}** уже в сохранёнках.", ephemeral=True)
        return
    user_list.append({
        "title": target.title,
        "duration_str": target.duration_str,
        "query_or_url": target.query_or_url,
    })
    save_saved_tracks(saves)
    await player.refresh_panel(user_id=interaction.user.id)
    await interaction.response.send_message(f"Сохранено (#{len(user_list)}): **{target.title}**.")


@bot.tree.command(name="saved", description="Показать список сохранённых треков")
async def slash_saved(interaction: discord.Interaction) -> None:
    if not has_allowed_role(interaction.user):
        await interaction.response.send_message(NO_ROLE_MESSAGE, ephemeral=True)
        return
    user_id = str(interaction.user.id)
    saves = load_saved_tracks()
    user_list = saves.get(user_id, [])
    if not user_list:
        await interaction.response.send_message("Сохранённых треков пока нет.", ephemeral=True)
        return
    lines = [f"`{i}.` {item['title']} (`{item.get('duration_str', '--:--')}`)" for i, item in enumerate(user_list, start=1)]
    embed = discord.Embed(
        title=f"💾 Сохранёнки — {interaction.user.display_name}",
        description="\n".join(lines[:20]),
        color=discord.Color.from_rgb(88, 101, 242),
    )
    embed.set_footer(text="Включить: /playsaved <номер> | Удалить: /delsaved <номер>")
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="playsaved", description="Включить трек из сохранёнок по номеру")
@app_commands.describe(index="Номер трека из /saved")
async def slash_playsaved(interaction: discord.Interaction, index: int) -> None:
    if not has_allowed_role(interaction.user):
        await interaction.response.send_message(NO_ROLE_MESSAGE, ephemeral=True)
        return
    if not interaction.guild or not isinstance(interaction.user, discord.Member) or not interaction.channel:
        await interaction.response.send_message("Команда работает только на сервере.", ephemeral=True)
        return
    user_id = str(interaction.user.id)
    saves = load_saved_tracks()
    user_list = saves.get(user_id, [])
    if index < 1 or index > len(user_list):
        await interaction.response.send_message(f"Укажи номер от `1` до `{len(user_list)}`.", ephemeral=True)
        return
    try:
        await interaction.response.defer()
    except discord.NotFound:
        return
    try:
        msg = await enqueue_and_start(
            guild=interaction.guild,
            channel_for_panel=interaction.channel,
            member=interaction.user,
            guild_voice_client=interaction.guild.voice_client,
            query=user_list[index - 1]["query_or_url"],
        )
        await interaction.followup.send(msg)
    except Exception as exc:
        try:
            await interaction.followup.send(f"Ошибка при запуске: {exc}")
        except discord.NotFound:
            pass


@bot.tree.command(name="delsaved", description="Удалить трек из сохранёнок по номеру")
@app_commands.describe(index="Номер трека из /saved")
async def slash_delsaved(interaction: discord.Interaction, index: int) -> None:
    if not has_allowed_role(interaction.user):
        await interaction.response.send_message(NO_ROLE_MESSAGE, ephemeral=True)
        return
    user_id = str(interaction.user.id)
    saves = load_saved_tracks()
    user_list = saves.get(user_id, [])
    if index < 1 or index > len(user_list):
        await interaction.response.send_message(f"Укажи номер от `1` до `{len(user_list)}`.", ephemeral=True)
        return
    removed = user_list.pop(index - 1)
    save_saved_tracks(saves)
    if interaction.guild:
        await get_player(interaction.guild.id).refresh_panel(user_id=interaction.user.id)
    await interaction.response.send_message(f"Удалено из сохранёнок: **{removed['title']}**.")


# --- ПРЕФИКСНЫЕ КОМАНДЫ (!) ---

@bot.command(name="play", aliases=["p"])
async def play_cmd(ctx: commands.Context, *, query: str) -> None:
    if not ctx.guild or not isinstance(ctx.author, discord.Member):
        return
    status_msg = await ctx.send(f"Ищу трек: `{query}`...")
    try:
        msg = await enqueue_and_start(
            guild=ctx.guild,
            channel_for_panel=ctx.channel,
            member=ctx.author,
            guild_voice_client=ctx.voice_client,
            query=query,
        )
        await status_msg.edit(content=msg)
    except Exception as exc:
        await status_msg.edit(content=f"Ошибка при поиске трека: {exc}")


@bot.command(name="setbanner")
async def setbanner_cmd(ctx: commands.Context, *, path: str) -> None:
    if not ctx.guild:
        return
    p = Path(path)
    if not p.is_absolute():
        p = BASE_DIR / p
    if not p.exists() or not p.is_file():
        await ctx.send(f"Файл не найден: `{path}`")
        return
    set_guild_banner(ctx.guild.id, path)
    player = get_player(ctx.guild.id)
    await send_fresh_panel(player, ctx.channel, user_id=ctx.author.id, status_note=f"Баннер: {p.name}")
    await ctx.send(f"Баннер установлен: `{p.name}`.")


@bot.command(name="clearbanner")
async def clearbanner_cmd(ctx: commands.Context) -> None:
    if not ctx.guild:
        return
    set_guild_banner(ctx.guild.id, None)
    player = get_player(ctx.guild.id)
    await player.refresh_panel("Баннер отключён.", user_id=ctx.author.id)
    await ctx.send("Баннер отключён.")


@bot.command(name="delsaved")
async def delsaved_cmd(ctx: commands.Context, index: int) -> None:
    user_id = str(ctx.author.id)
    saves = load_saved_tracks()
    user_list = saves.get(user_id, [])
    if index < 1 or index > len(user_list):
        await ctx.send(f"Укажи номер от `1` до `{len(user_list)}`.")
        return
    removed = user_list.pop(index - 1)
    save_saved_tracks(saves)
    if ctx.guild:
        await get_player(ctx.guild.id).refresh_panel(user_id=ctx.author.id)
    await ctx.send(f"Удалено из сохранёнок: **{removed['title']}**.")


@bot.command(name="saved", aliases=["favs"])
async def saved_cmd(ctx: commands.Context) -> None:
    user_id = str(ctx.author.id)
    saves = load_saved_tracks()
    user_list = saves.get(user_id, [])
    if not user_list:
        await ctx.send("У тебя пока нет сохранённых треков.")
        return
    lines = [f"`{i}.` {item['title']} (`{item.get('duration_str', '--:--')}`)" for i, item in enumerate(user_list, start=1)]
    embed = discord.Embed(
        title=f"💾 Сохранёнки — {ctx.author.display_name}",
        description="\n".join(lines[:20]),
        color=discord.Color.from_rgb(88, 101, 242),
    )
    embed.set_footer(text="Включить: !playsaved <номер> | Удалить: !delsaved <номер>")
    await ctx.send(embed=embed)


@bot.command(name="playsaved", aliases=["ps"])
async def playsaved_cmd(ctx: commands.Context, index: int) -> None:
    user_id = str(ctx.author.id)
    saves = load_saved_tracks()
    user_list = saves.get(user_id, [])
    if index < 1 or index > len(user_list):
        await ctx.send(f"Укажи номер от `1` до `{len(user_list)}`.")
        return
    await play_cmd(ctx, query=user_list[index - 1]["query_or_url"])


if __name__ == "__main__":
    bot.run(load_token())