"""Запись голосового канала Lolka / Discord. Python 3.11+. Конфигурация через окружение."""

import asyncio
import importlib.util
import logging
import os
import queue
import tempfile
import threading
import time
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import UTC, datetime

import av
import numpy as np

PLATFORM = os.getenv("BOT_PLATFORM", "auto").strip().lower()
if PLATFORM == "auto":
    PLATFORM = "lolka" if importlib.util.find_spec("lolka") else "discord"
if PLATFORM == "lolka":
    import lolka as api
elif PLATFORM == "discord":
    import discord as api
else:
    raise SystemExit("BOT_PLATFORM должен быть lolka, discord или auto.")
if not hasattr(api, "sinks") or not hasattr(api, "Bot"):
    raise SystemExit(
        "Установите pylolka для Lolka или py-cord[voice] для Discord в чистое окружение."
    )

log = logging.getLogger("recorder")
RATE = 48000
BITRATE = 64000


def number(name, default, low, high):
    value = os.getenv(name, str(default)).strip()
    if not value.isdecimal() or not low <= int(value) <= high:
        raise ValueError(f"{name} должен быть целым числом от {low} до {high}.")
    return int(value)


LOG_CHANNEL_ID = number("LOG_CHANNEL_ID", 1027722413656064, 1, 2**64 - 1)
roles = os.getenv(
    "ADMIN_ROLE_IDS",
    "765975477206016,765975478942720,765975477779456,848824057070592,"
    "765975473830912,765975473290240,765975476091904,765975471602688,"
    "765975471029248,765975472176128,851930192151552,765975469358080,765975467654144",
).split(",")
if any(not r.strip().isdecimal() or not 0 < int(r) < 2**64 for r in roles):
    raise ValueError("ADMIN_ROLE_IDS должен содержать ID ролей через запятую.")
ADMIN_ROLE_IDS = frozenset(map(int, roles))
MAX_MINUTES = number("MAX_MINUTES", 90, 1, 240)
EMPTY_SECONDS = number("EMPTY_SECONDS", 30, 0, 3600)
UPLOAD_CAP = number("UPLOAD_MIB", 95, 1, 100) * 1024**2
intents = api.Intents.default()
intents.voice_states = True
intents.guilds = True
bot = api.Bot(intents=intents, allowed_mentions=api.AllowedMentions.none())


def duration(seconds):
    m, s = divmod(max(0, int(seconds)), 60)
    return f"{m:02}:{s:02}"


class Parts:
    """One independent MP3 per attachment. All I/O runs on the mixer thread."""

    def __init__(self, limit):
        self.limit = limit
        self.seconds = ((limit - 16384) // (BITRATE // 8))
        if self.seconds < 1:
            raise ValueError("Недостаточный лимит вложения.")
        self.resources = ExitStack()
        self.files = []
        self.container = None
        self.stream = None
        self.frames = 0

    def add(self, self_samples):
        if self.container is None:
            out = self.resources.enter_context(tempfile.TemporaryFile(mode="w+b"))
            self.files.append(out)
            self.container = av.open(out, mode="w", format="mp3")
            self.stream = self.container.add_stream("libmp3lame", rate=RATE)
            self.stream.codec_context.layout = "mono"
            self.stream.codec_context.bit_rate = BITRATE
            self.frames = 0
        # Soft knee only on peaks: a lone quiet speaker stays at the original level.
        data = self_samples.astype(np.float32)
        loud = np.abs(data) > 24000
        data[loud] = np.sign(data[loud]) * (
            24000 + 8700 * np.tanh((np.abs(data[loud]) - 24000) / 8700)
        )
        frame = av.AudioFrame.from_ndarray(
            data.astype(np.int16)[None, :], format="s16", layout="mono"
        )
        frame.sample_rate = RATE
        self.container.mux(self.stream.encode(frame))
        self.frames += len(self_samples)
        if self.frames >= self.seconds * RATE:
            self.finish()

    def finish(self):
        if self.container is not None:
            container, self.container = self.container, None
            try:
                container.mux(self.stream.encode(None))
            finally:
                container.close()
                if self.files[-1].seek(0, 2) > self.limit:
                    raise ValueError("Превышен размер файла.")

    def close(self):
        try:
            if self.container is not None:
                self.container.close()
        except Exception:
            log.exception("Ошибка закрытия MP3")
        finally:
            self.container = None
            self.resources.close()
            self.files.clear()


class Mixer:
    """Mix incoming PCM in one-second blocks, keeping a second for network jitter."""

    def __init__(self, output):
        self.output = output
        self.blocks = {}
        self.cursor = {}
        self.first = self.end = 0
        self.audible = False

    def push(self, stamp, uid, pcm):
        stereo = np.frombuffer(pcm, dtype="<i2").reshape(-1, 2)
        mono = (stereo[:, 0].astype(np.int32) + stereo[:, 1]) // 2
        expected = max(0, stamp - len(mono))
        pos = self.cursor.get(uid, expected)
        if abs(pos - expected) > RATE // 12:
            pos = expected
        pos = max(pos, self.first * RATE)
        self.cursor[uid] = pos + len(mono)
        self.end = max(self.end, pos + len(mono))
        self.flush_until(max(0, pos // RATE - 1))
        if not mono.any():
            return
        self.audible = True
        while len(mono):
            sec, offset = divmod(pos, RATE)
            if sec not in self.blocks:
                self.blocks[sec] = np.zeros(RATE, dtype=np.int32)
            n = min(RATE - offset, len(mono))
            self.blocks[sec][offset : offset + n] += mono[:n]
            pos += n
            mono = mono[n:]

    def flush_until(self, second):
        while self.first < second:
            samples = self.blocks.pop(self.first, None)
            if samples is None:
                samples = np.zeros(RATE, dtype=np.int32)
            self.output.add(samples[: min(RATE, self.end - self.first * RATE)])
            self.first += 1

    def finish(self, stamp):
        if self.audible:
            self.end = max(self.end, stamp)
            self.flush_until((self.end + RATE - 1) // RATE)
        self.output.finish()


class Recorder(api.sinks.Sink):
    _sink_listeners = {}

    def walk_children(self, *, with_self=False):
        return iter((self,) if with_self else ())

    def is_opus(self):
        return False

    def __init__(self, limit, clock=time.monotonic):
        super().__init__()
        self.clock = clock
        self.started = clock()
        self.pause_at = self.stopped = None
        self.paused_time = 0.0
        self.lock = threading.RLock()
        self.people = set()
        self.parts = Parts(limit)
        self.mixer = Mixer(self.parts)
        self.pending = queue.Queue(maxsize=1024)
        self.queued_bytes = 0
        self.discard = threading.Event()
        self.failed = threading.Event()
        self.drops = 0
        self.thread = threading.Thread(target=self._run, name="voice-mp3", daemon=True)
        self.thread.start()

    def elapsed(self):
        with self.lock:
            row = self.stopped if self.stopped is not None else self.clock()
            if self.pause_at is not None:
                row = self.pause_at
            return max(0, row - self.started - self.paused_time)

    def pause(self, value):
        with self.lock:
            if self.stopped is not None or value == (self.pause_at is not None):
                return False
            if value:
                self.pause_at = self.clock()
            else:
                self.paused_time += self.clock() - self.pause_at
                self.pause_at = None
            return True

    def write(self, data, user):
        raw = getattr(data, "pcm", data)
        if not raw or len(raw) % 4 or len(raw) > RATE * 4:
            return
        uid = getattr(user, "id", user)
        if uid is None:
            uid = getattr(getattr(data, "packet", None), "ssrc", None)
        with self.lock:
            if self.stopped is not None or self.pause_at is not None or self.failed.is_set():
                return
            try:
                if self.queued_bytes + len(raw) > 2 * 1024**2:
                    raise queue.Full
                self.pending.put_nowait((int(self.elapsed() * RATE), uid, bytes(raw)))
                self.queued_bytes += len(raw)
                self.people.add(uid)
            except queue.Full:
                self.drops += 1

    def cleanup(self):
        with self.lock:
            if self.stopped is None:
                if self.pause_at is not None:
                    self.paused_time += self.clock() - self.pause_at
                    self.pause_at = None
                self.stopped = self.clock()
                self.finished = True

    def _run(self):
        try:
            while not self.discard.is_set():
                try:
                    data = self.pending.get(timeout=0.1)
                except queue.Empty:
                    with self.lock:
                        if self.stopped is not None and self.pending.empty():
                            break
                    continue
                with self.lock:
                    self.queued_bytes -= len(data[2])
                self.mixer.push(*data)
            if not self.discard.is_set():
                self.mixer.finish(int(self.elapsed() * RATE))
        except Exception:
            self.failed.set()
            log.exception("Ошибка обработки PCM")

    def finish(self, cancel=False):
        if cancel:
            self.discard.set()
        self.cleanup()
        self.thread.join()
        if cancel or self.failed.is_set() or not self.mixer.audible:
            self.parts.close()


@dataclass
class Session:
    gid: int
    voice: object
    author: int
    seconds: int
    stamp: str = field(default_factory=lambda: datetime.now(UTC).strftime("%Y%m%d_%H%M%S"))
    vc: object = None
    sink: Recorder | None = None
    target: object = None
    notice: object = None
    watch: asyncio.Task | None = None
    ending: asyncio.Task | None = None
    done: asyncio.Event = field(default_factory=asyncio.Event)
    marks: list = field(default_factory=list)
    problem: bool = False
    empty_since: float | None = None
    disconnected_since: float | None = None
    move_pending: bool = False
    ready: bool = False
    notice_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


sessions: dict[int, Session] = {}


def can_manage(member):
    guild_id = getattr(getattr(member, "guild", None), "id", None)
    return any(r.id != guild_id and r.id in ADMIN_ROLE_IDS for r in getattr(member, "roles", ()))


async def allowed(ctx):
    if not ctx.guild:
        await ctx.respond("Эта команда доступна только на сервере.", ephemeral=True)
    elif not can_manage(ctx.author):
        await ctx.respond("Для управления записью нужна разрешенная роль.", ephemeral=True)
    else:
        return True
    return False


class SetupError(Exception):
    pass


async def destination(guild):
    channel = bot.get_channel(LOG_CHANNEL_ID)
    if channel is None:
        channel = await bot.fetch_channel(LOG_CHANNEL_ID)
    if getattr(getattr(channel, "guild", None), "id", None) != guild.id:
        raise SetupError("Канал логов должен находиться на этом же сервере.")
    if not hasattr(channel, "send"):
        raise SetupError("Укажите текстовый канал для логов.")
    p = channel.permissions_for(guild.me)
    if not (p.view_channel and p.send_messages and p.attach_files):
        raise SetupError("Боту нужны доступ к логам, отправка сообщений и прикрепление файлов.")
    return channel


def check_voice(ctx):
    voice = getattr(getattr(ctx.author, "voice", None), "channel", None)
    if voice is None:
        raise SetupError("Сначала войдите в голосовую канал.")
    p = voice.permissions_for(ctx.guild.me)
    if not (p.view_channel and p.connect):
        raise SetupError("Боту нужны права видеть голосовой канал и подключаться к нему.")
    return voice


def board(s):
    state = "⏸ Запись на паузе" if s.sink and s.sink.pause_at is not None else "🔴 Идет запись"
    return (
        f"{state} • <#{s.voice.id}> • начал <@{s.author}> • лимит {s.seconds // 60} мин.\n"
        "Записываются голоса участников. Управление — `/pause`, `/resume`, `/stop`, `/cancel`."
    )


async def update_notice(s, text):
    if s.notice is None:
        return
    try:
        async with s.notice_lock:
            if text is None:
                if s.ending:
                    return
                text = board(s)
            await asyncio.wait_for(s.notice.edit(content=text), 10)
    except Exception:
        log.exception("Не удалось обновить уведомление на сервере %s", s.gid)


async def disconnect(vc):
    if vc is None:
        return True
    try:
        await asyncio.wait_for(vc.disconnect(force=True), 12)
        return True
    except Exception:
        log.exception("Не удалось отключить голосового клиента")
        return False


def request_end(s, reason, cancel=False, *, natural=False):
    if s.ending is None and sessions.get(s.gid) is s and s.sink is not None:
        if cancel:
            s.sink.discard.set()
        s.sink.cleanup()
        s.ending = asyncio.create_task(finalize(s, reason, cancel, natural))
    return s.ending


def recorded(s, error):
    if s.done.is_set():
        return
    s.done.set()
    if isinstance(error, BaseException):
        s.problem = True
        log.warning("Голосовой клиент завершился с ошибкой %s", type(error).__name__)
    s.sink.cleanup()
    request_end(s, "голосовое соединение завершено", natural=True)


async def upload(s):
    parts = s.sink.parts
    total = len(parts.files)
    sent = 0
    if not total:
        return "Аудио не получено. Проверьте голосовой соединение и права бота."
    details = f"🎙 <#{s.voice.id}> • канал <@{s.author}> • {duration(s.sink.elapsed())}"
    if s.sink.drops or s.problem:
        details += "\n⚠️ Запись может быть неполной."
    if s.marks:
        details += "\n" + "\n".join(s.marks)
    try:
        for i, fp in enumerate(parts.files, 1):
            fp.seek(0)
            filename = f"rec_{s.stamp}_{i:03}.mp3"
            message = (details if i == 1 else "Продолжение") + f"\nЧасть {i}/{total}"
            f = api.File(fp, filename=filename)
            try:
                await asyncio.wait_for(s.target.send(message, file=f), 120)
            finally:
                f.close()
            sent += 1
    except Exception:
        log.exception("Ошибка отправки в канал логов сервера %s", s.gid)
        return f"⚠️ Подтверждена отправка {sent} из {total} частей. Проверьте канал логов."
    return f"В логи отправлено частей MP3 — {sent}."


async def finalize(s, reason, cancel, natural):
    if s.watch and s.watch is not asyncio.current_task():
        s.watch.cancel()
    outcome = "Не удалось обработать запись."
    offline = False
    try:
        if not natural and not s.done.is_set():
            try:
                s.vc.stop_recording()
                await asyncio.wait_for(s.done.wait(), 5)
            except Exception:
                s.problem = True
                log.exception("Нет подтверждения остановки записи на сервере %s", s.gid)
        offline = await disconnect(s.vc)
        await update_notice(s, f"⏹ Запись завершена ({reason}). Обработка…")
        await asyncio.to_thread(s.sink.finish, cancel)
        if cancel:
            outcome = "Запись отменена и удалена без отправки."
        elif s.sink.failed.is_set():
            outcome = "Не удалось создать MP3. Проверьте журнал процесса и свободное место."
        else:
            outcome = await upload(s)
    except Exception:
        log.exception("Ошибка завершения записи")
    finally:
        if s.sink.thread.is_alive():
            await asyncio.to_thread(s.sink.finish, True)
        try:
            s.sink.parts.close()
        finally:
            if sessions.get(s.gid) is s:
                sessions.pop(s.gid)
    if not offline:
        outcome += " Проверьте отключение бота от голосового канала."
    text = f"⏹ {duration(s.sink.elapsed())} • {reason}. {outcome}"
    await update_notice(s, text)
    return text


def stop_reason(s, now):
    if s.sink.failed.is_set():
        return "ошибка обработки звука"
    if s.sink.elapsed() >= s.seconds:
        return "достигнут лимит времени"
    if not s.vc.is_connected():
        if s.disconnected_since is None:
            s.disconnected_since = now
        elif now >= s.disconnected_since + 10:
            return "потеряно соединение"
    else:
        s.disconnected_since = None
        ch_id = getattr(getattr(s.vc, "channel", None), "id", None)
        if ch_id is not None and ch_id != s.voice.id:
            return "бот перемещен в другой канал"
    if EMPTY_SECONDS:
        states = getattr(s.voice, "voice_states", None)
        if states is not None:
            bots = {m.id for m in s.voice.members if m.bot}
            bots.add(s.voice.guild.me.id)
            if set(states) - bots:
                s.empty_since = None
            elif s.empty_since is None:
                s.empty_since = now
            elif now >= s.empty_since + EMPTY_SECONDS:
                return "канал опустел"
    return None


async def watchdog(s):
    try:
        while sessions.get(s.gid) is s and not s.ending:
            await asyncio.sleep(1)
            reason = stop_reason(s, time.monotonic())
            if reason:
                request_end(s, reason)
                return
    except Exception:
        log.exception("Ошибка контроля состояния")
        request_end(s, "ошибка контроля состояния")


@bot.event
async def on_voice_state_update(member, before, after):
    s = sessions.get(member.guild.id)
    if not s or not s.ready or member.guild.me or member.id != member.guild.me.id or s.ending:
        return
    after_id = getattr(getattr(after, "channel", None), "id", None)
    if after_id != s.voice.id:
        s.move_pending = True
        request_end(s, "бот покинул исходный канал")


@bot.slash_command(
    name="rec", description="Начать запись с согласия участников. minutes — лимит в минутах"
)
async def record(
    ctx,
    minutes: api.Option(
        int, "Длительность в минутах (без учета пауз)", min_value=1, max_value=MAX_MINUTES
    ) = MAX_MINUTES,
):
    if not await allowed(ctx):
        return
    if not 1 <= minutes <= MAX_MINUTES:
        return await ctx.respond(f"Укажите от 1 до {MAX_MINUTES} мин.", ephemeral=True)
    gid = ctx.guild.id
    if gid in sessions or ctx.guild.voice_client:
        return await ctx.respond(
            "Уже есть подключение или обработка. Используйте `/rec_status`.", ephemeral=True
        )
    try:
        voice = check_voice(ctx)
    except SetupError as exc:
        return await ctx.respond(str(exc), ephemeral=True)
    s = Session(gid, voice, ctx.author.id, minutes * 60)
    sessions[gid] = s
    running = False
    try:
        await ctx.defer(ephemeral=True)
        s.target = await destination(ctx.guild)
        av.codec.Codec("libmp3lame", "w")
        if ctx.guild.voice_client:
            raise SetupError("У бота уже есть голосовое подключение.")
        try:
            s.vc = await voice.connect(timeout=15.0, reconnect=True)
        except BaseException:
            s.vc = ctx.guild.voice_client
            raise
        await asyncio.sleep(0.5)
        if not s.vc.is_connected():
            raise SetupError("Не удалось удержать голосовое соединение.")
        ch_id = getattr(getattr(s.vc, "channel", None), "id", None)
        if ch_id is not None and ch_id != voice.id:
            raise SetupError("Соединение с исходным каналом потеряно.")
        s.notice = await ctx.channel.send(board(s))
        limit = min(UPLOAD_CAP, getattr(ctx.guild, "filesize_limit", None) or UPLOAD_CAP)
        s.sink = Recorder(limit)
        s.sink.vc = s.vc
        loop = asyncio.get_running_loop()

        def after(arg=None, error=None):
            err = error if error is not None else (arg if isinstance(arg, BaseException) else None)
            if not loop.is_closed():
                loop.call_soon_threadsafe(recorded, s, err)

        s.vc.start_recording(s.sink, after)
        s.ready = True
        s.watch = asyncio.create_task(watchdog(s))
        running = True
    except SetupError as exc:
        message = str(exc)
    except Exception:
        log.exception("Ошибка запуска записи")
        message = "Не удалось начать запись. Проверьте `/rec_check` и журнал процесса."
    finally:
        if not running:
            s.done.set()
            if s.sink:
                await asyncio.to_thread(s.sink.finish, True)
                s.sink.parts.close()
            await disconnect(s.vc)
            if sessions.get(gid) is s:
                sessions.pop(gid)
            await update_notice(s, "Запись не началась.")
    if running:
        message = "Запись запущена. `/rec_status` покажет, поступает ли звук."
        if PLATFORM == "discord":
            message += (
                "\nВ Discord прием аудио может быть ограничен DAVE. Проверьте звук в начале звонка."
            )
        await ctx.followup.send(message, ephemeral=True)


async def active(ctx):
    if not await allowed(ctx):
        return
    s = sessions.get(ctx.guild.id)
    if not s:
        await ctx.respond("Запись не запущена.", ephemeral=True)
    elif s.ending or not s.sink:
        await ctx.respond("Идет подключение или завершение записи.", ephemeral=True)
    else:
        return s


async def end_command(ctx, cancel):
    s = await active(ctx)
    if not s:
        return
    job = request_end(s, "отменено" if cancel else "остановлено вручную", cancel)
    await ctx.defer(ephemeral=True)
    text = await asyncio.shield(job)
    await ctx.followup.send(text, ephemeral=True)


@bot.slash_command(name="stop", description="Остановить запись и отправить MP3 в канал логов")
async def stop_recording(ctx):
    await end_command(ctx, False)


@bot.slash_command(name="cancel", description="Отменить запись и удалить звук без отправки")
async def cancel_recording(ctx):
    await end_command(ctx, True)


async def toggle(ctx, paused):
    s = await active(ctx)
    if not s:
        return
    if not s.sink.pause(paused):
        return await ctx.respond("Этот режим уже установлен.", ephemeral=True)
    await ctx.respond("Пауза." if paused else "Запись продолжена.", ephemeral=True)
    if not s.ending:
        await update_notice(s, None)


@bot.slash_command(name="pause", description="Приостановить запись. Лимит времени не расходуется")
async def pause_recording(ctx):
    await toggle(ctx, True)


@bot.slash_command(name="resume", description="Продолжить запись без тишины на месте паузы")
async def resume_recording(ctx):
    await toggle(ctx, False)


@bot.slash_command(name="mark", description="Добавить метку времени к записи в логах")
async def mark(ctx, label: api.Option(str, "Название события, до 60 символов")):
    s = await active(ctx)
    if not s:
        return
    label = " ".join(label.split())
    if not 1 <= len(label) <= 60 or len(s.marks) >= 10:
        return await ctx.respond("Допускается до 10 меток по 1–60 символов.", ephemeral=True)
    line = f"• `{duration(s.sink.elapsed())}` — {api.utils.escape_markdown(label)}"
    s.marks.append(line)
    await ctx.respond(f"Метка добавлена: {line}", ephemeral=True)


@bot.slash_command(name="rec_status", description="Проверить время, прием аудио и состояние записи")
async def status(ctx):
    if not await allowed(ctx):
        return
    s = sessions.get(ctx.guild.id)
    if not s:
        text = "Активной записи нет. Для запуска — `/rec`."
    elif s.ending:
        text = "Запись остановлена. Идет обработка."
    elif not s.sink:
        text = "Подключаюсь к голосовому каналу."
    else:
        remaining = s.seconds - s.sink.elapsed()
        with s.sink.lock:
            people_count = len(s.sink.people)
            drops_count = s.sink.drops
        text = (
            f"{board(s)}\nВ записи `{duration(s.sink.elapsed())}` • до автоостановки `{duration(remaining)}`\n"
            f"Источников аудио — {people_count} • меток — {len(s.marks)}\n"
            f"Пропущено пакетов — {drops_count}"
        )
        if not s.sink.mixer.audible:
            text += "\n⚠️ Пока нет звука. Попросите участников сказать несколько слов."
    await ctx.respond(text, ephemeral=True)


@bot.slash_command(
    name="rec_check", description="Проверить подключение, канал логов и кодировщик без записи"
)
async def check(ctx):
    if not await allowed(ctx):
        return
    await ctx.defer(ephemeral=True)
    lines = [f"**{PLATFORM}** (`{api.__version__}`) • максимум `{MAX_MINUTES}` мин."]
    try:
        await destination(ctx.guild)
        lines.append("✅ Доступ к логам и отправка вложений.")
    except SetupError as exc:
        lines.append(str(exc))
    except Exception:
        log.exception("Проверка логов")
        lines.append("Канал логов недоступен. Проверьте `LOG_CHANNEL_ID`.")
    try:
        check_voice(ctx)
        lines.append("✅ Есть право подключения к вашему каналу.")
    except SetupError as exc:
        lines.append(str(exc))
    try:
        av.codec.Codec("libmp3lame", "w")
        with tempfile.TemporaryFile() as temp:
            temp.write(b"test")
        lines.append("✅ Кодировщик MP3 и временная папка доступны.")
    except Exception:
        log.exception("Проверка MP3")
        lines.append("Ошибка MP3 или временной папки.")
    lines.append("Команды — `/rec`, `/rec_status`, `/mark`, `/pause`, `/resume`, `/stop`, `/cancel`.")
    await ctx.followup.send("\n".join(lines), ephemeral=True)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    token = os.getenv("BOT_TOKEN", "").strip()
    if not token:
        raise SystemExit("Задайте BOT_TOKEN в переменных окружения.")
    log.info("Запуск %s %s", PLATFORM, api.__version__)
    bot.run(token)

