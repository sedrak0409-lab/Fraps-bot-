import os
import gc
import subprocess
import traceback

try:
    import lolka as discord
    from lolka.ext import commands
except ImportError:
    import discord
    from discord.ext import commands

TOKEN = os.getenv("BOT_TOKEN")
LOG_CHANNEL_ID = 1027271922681856

# Сюда можно вписать ID ролей админов через запятую, например [111111, 222222]
ADMIN_ROLE_IDS = []

intents = discord.Intents.default()
bot = commands.Bot(intents=intents)
connections = {}

def is_admin(member):
    if not ADMIN_ROLE_IDS:
        return True
    return any(role.id in ADMIN_ROLE_IDS for role in getattr(member, "roles", []))

async def once_done(sink: discord.sinks.WaveSink, channel: discord.TextChannel, starter_name: str, *args):
    temp_paths = []
    try:
        if sink.vc and sink.vc.is_connected():
            await sink.vc.disconnect()

        files = []
        for user_id, audio in sink.audio_data.items():
            wav_path = f"/tmp/fraps_{user_id}.wav"
            mp3_path = f"/tmp/fraps_{user_id}.mp3"
            temp_paths.extend([wav_path, mp3_path])

            audio.file.seek(0)
            with open(wav_path, "wb") as f:
                f.write(audio.file.read())

            # Сжимаем в mp3, чтобы открывалось на телефоне и мало весило
            res = subprocess.run(
                ["ffmpeg", "-y", "-i", wav_path, "-b:a", "64k", mp3_path],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL
            )

            if res.returncode == 0 and os.path.exists(mp3_path):
                files.append(discord.File(mp3_path, filename=f"fraps_{user_id}.mp3"))
            else:
                audio.file.seek(0)
                files.append(discord.File(audio.file, filename=f"fraps_{user_id}.wav"))

        target_channel = bot.get_channel(LOG_CHANNEL_ID) or channel
        if files:
            await target_channel.send(
                f"🎙 **Запись голосового канала завершена** (запускал: {starter_name}):",
                files=files
            )
        else:
            await target_channel.send(f"Запись пустая (никто не говорил). Запускал: {starter_name}")
    except Exception as e:
        print("Ошибка при сохранении записи:", e)
        traceback.print_exc()
    finally:
        for p in temp_paths:
            if os.path.exists(p):
                os.remove(p)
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
        vc.start_recording(discord.sinks.WaveSink(), once_done, ctx.channel, ctx.author.display_name)
        await ctx.followup.send("🔴 **Запись пошла!** Чтобы остановить и отправить файл в логи, введи `/stop`.")
    except Exception as e:
        connections.pop(ctx.guild.id, None)
        print("Ошибка при запуске записи:", e)
        await ctx.followup.send("❌ Не удалось начать запись. Попробуй ещё раз через пару секунд.")

@bot.slash_command(name="stop", description="Остановить запись и отправить аудио")
async def stop_recording(ctx: discord.ApplicationContext):
    if not is_admin(ctx.author):
        return await ctx.respond("❌ У тебя нет прав для использования этой команды.", ephemeral=True)

    if ctx.guild.id in connections:
        try:
            vc = connections.pop(ctx.guild.id)
            vc.stop_recording()
            await ctx.respond("⏹ **Останавливаю запись и сохраняю звук...**")
        except Exception as e:
            print("Ошибка при остановке записи:", e)
            await ctx.respond("⚠️ Возникла ошибка при остановке записи, но бот освобождён.", ephemeral=True)
    else:
        await ctx.respond("❌ Бот сейчас ничего не записывает.", ephemeral=True)

bot.run(TOKEN)

