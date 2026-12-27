import os
import io
import gc
import time
import wave
import traceback
import numpy as np
import av

try:
    import lolka as discord
    from lolka.ext import commands
except ImportError:
    import discord
    from discord.ext import commands

TOKEN = os.getenv("BOT_TOKEN")
LOG_CHANNEL_ID = 1027271922681856
ADMIN_ROLE_IDS = []

intents = discord.intents.default()
bot = commands.Bot(intents=intents)
connections = {}


def is_admin(member):
    if not ADMIN_ROLE_IDS:
        return True
    return any(role.id in ADMIN_ROLE_IDS for role in getattr(member, "roles", []))


class TimedWaveSink(discord.sinks.WaveSink):
    def __init__(self):
        super().__init__()
        self.start_time = None
        self.written_bytes = {}

    def write(self, data, user):
        now = time.time()
        if self.start_time is None:
            self.start_time = now

        if user not in self.audio_data:
            self.audio_data[user] = discord.sinks.AudioData(io.BytesIO())
            self.written_bytes[user] = 0

        # Сколько байт должно быть записано к текущему моменту (192000 байт = 1 сек)
        expected_bytes = int((now - self.start_time) * 192000)
        # Выравниваем по 4 байта (1 сэмпл стерео 16-бит)
        expected_bytes -= expected_bytes % 4

        missing_bytes = expected_bytes - self.written_bytes[user]
        # Добавляем тишину только если пауза больше 0.15 сек (28800 байт), чтобы не резать слова
        if missing_bytes > 28800:
            self.audio_data[user].write(b"\x00" * missing_bytes)
            self.written_bytes[user] += missing_bytes

        self.audio_data[user].write(data)
        self.written_bytes[user] += len(data)


def mix_and_compress_to_mp3(audio_data_dict):
    tracks = []
    sample_rate = 48000
    channels = 2

    for user_id, audio in audio_data_dict.items():
        audio.file.seek(0)
        raw = audio.file.read()
        if not raw:
            continue
        with wave.open(io.BytesIO(raw), "rb") as wf:
            sample_rate = wf.getframerate()
            channels = wf.getnchannels()
            sampwidth = wf.getsampwidth()
            frames = wf.readframes(wf.getnframes())
            if sampwidth == 2 and frames:
                arr = np.frombuffer(frames, dtype=np.int16).astype(np.int32)
                tracks.append(arr)

    if not tracks:
        return None

    # Выравниваем дорожки по длине и сводим в один общий канал
    max_len = max(len(t) for t in tracks)
    mixed = np.zeros(max_len, dtype=np.int32)
    for t in tracks:
        mixed[:len(t)] += t

    # Защита от перегруза громкости при наложении голосов
    mixed = np.clip(mixed, -32768, 32767).astype(np.int16)

    # Переводим в формат (кадры, каналы) и сжимаем в MP3 через PyAV
    if channels > 1:
        mixed = mixed.reshape(-1, channels)
        layout = "stereo"
    else:
        mixed = mixed.reshape(-1, 1)
        layout = "mono"

    out_buf = io.BytesIO()
    with av.open(out_buf, mode="w", format="mp3") as container:
        stream = container.add_stream("mp3", rate=sample_rate)
        stream.bit_rate = 64000

        # Режем на чанки по 1152 сэмпла для стабильного кодирования MP3
        chunk_size = 1152
        for i in range(0, len(mixed), chunk_size):
            chunk = np.ascontiguousarray(mixed[i:i + chunk_size].T)
            frame = av.AudioFrame.from_ndarray(chunk, format="s16p", layout=layout)
            frame.sample_rate = sample_rate
            for packet in stream.encode(frame):
                container.mux(packet)

        for packet in stream.encode(None):
            container.mux(packet)

    out_buf.seek(0)
    return out_buf


async def once_done(sink: TimedWaveSink, channel: discord.TextChannel, starter_name: str, *args):
    try:
        target_channel = bot.get_channel(LOG_CHANNEL_ID) or await bot.fetch_channel(LOG_CHANNEL_ID)
    except Exception:
        target_channel = channel

    try:
        if sink.vc and sink.vc.is_connected():
            await sink.vc.disconnect()

        if not sink.audio_data:
            return await target_channel.send(f"⚠️ Запись пустая (никто не говорил). Запускал: {starter_name}")

        try:
            mp3_buf = mix_and_compress_to_mp3(sink.audio_data)
            if mp3_buf and mp3_buf.getbuffer().nbytes > 0:
                await target_channel.send(
                    f"🎙️ **Общий фрапс голосового канала** (запускал: {starter_name}):",
                    file=discord.File(mp3_buf, filename="obzvon.mp3")
                )
            else:
                await target_channel.send(f"⚠️ Запись оказалась пустой. Запускал: {starter_name}")
        except Exception as compress_err:
            # Страховка: если сжатие дало сбой, кидаем исходные дорожки, чтобы не потерять фрапс
            err_short = str(compress_err)[:200]
            fallback_files = []
            for uid, audio in sink.audio_data.items():
                audio.file.seek(0)
                data = audio.file.read()
                if data:
                    fallback_files.append(discord.File(io.BytesIO(data), filename=f"fraps_{uid}.wav"))
            if fallback_files:
                await target_channel.send(
                    f"⚠️ Не удалось сжать ({err_short}), отправляю обычные дорожки (запускал: {starter_name}):",
                    files=fallback_files
                )

    except Exception:
        err_text = traceback.format_exc()[-1000:]
        await target_channel.send(f"❌ **Критическая ошибка фрапса:**\n```py\n{err_text}\n```")
    finally:
        sink.audio_data.clear()
        gc.collect()


@bot.slash_command(name="rec", description="Зайти в голосовой канал и начать запись")
async def record(ctx: discord.ApplicationContext):
    if not is_admin(ctx.author):
        return await ctx.respond("❌ У тебя нет прав для использования этой команды.", ephemeral=True)

    if ctx.guild.id in connections:
        active_vc = connections[ctx.guild.id]
        ch_name = active_vc.channel.name if active_vc and active_vc.channel else "другом канале"
        return await ctx.respond(
            f"⚠️ Бот уже ведёт запись в **{ch_name}**. Сначала останови её через `/stop`.",
            ephemeral=True
        )

    voice = ctx.author.voice
    if not voice:
        return await ctx.respond("❌ Сначала зайди в голосовой канал!", ephemeral=True)

    await ctx.defer()

    try:
        vc = await voice.channel.connect(timeout=15.0, reconnect=True)
        connections[ctx.guild.id] = vc
        vc.start_recording(TimedWaveSink(), once_done, ctx.channel, ctx.author.display_name)
        await ctx.followup.send("🔴 **Запись пошла!** Чтобы остановить и отправить общий фрапс в логи, введи `/stop`.")
    except Exception as e:
        connections.pop(ctx.guild.id, None)
        await ctx.followup.send(f"❌ Не удалось начать запись: `{e}`")


@bot.slash_command(name="stop", description="Остановить запись и отправить аудио")
async def stop_recording(ctx: discord.ApplicationContext):
    if not is_admin(ctx.author):
        return await ctx.respond("❌ У тебя нет прав для использования этой команды.", ephemeral=True)

    if ctx.guild.id in connections:
        try:
            vc = connections.pop(ctx.guild.id)
            vc.stop_recording()
            await ctx.respond("⏹️ Останавливаю запись, свожу голоса и сжимаю в MP3...")
        except Exception as e:
            await ctx.respond(f"⚠️ Ошибка при остановке: `{e}`", ephemeral=True)
    else:
        await ctx.respond("❌ Бот сейчас ничего не записывает.", ephemeral=True)


bot.run(TOKEN)
