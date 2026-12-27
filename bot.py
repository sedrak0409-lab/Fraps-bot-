import os

try:
    import lolka as discord
    from lolka.ext import commands
except ImportError:
    import discord
    from discord.ext import commands

TOKEN = "MTAyNzE1NjMzNzQyNzQ1Nw.Fb27S_ceYQyUfD0lHsTnkSE3fX43SDgPgvH27_XqLKE"
LOG_CHANNEL_ID = 1027160870340610

intents = discord.Intents.default()
bot = commands.Bot(intents=intents)
connections = {}

async def once_done(sink: discord.sinks.WaveSink, channel: discord.TextChannel, *args):
    await sink.vc.disconnect()
    files = []
    for user_id, audio in sink.audio_data.items():
        files.append(discord.File(audio.file, filename=f"fraps_{user_id}.wav"))
    
    target_channel = bot.get_channel(LOG_CHANNEL_ID) or channel
    if files:
        await target_channel.send("🎙️ **Запись голосового канала завершена:**", files=files)
    else:
        await target_channel.send("Запись пустая (никто не говорил).")

@bot.slash_command(name="rec", description="Зайти в голосовой канал и начать запись")
async def record(ctx: discord.ApplicationContext):
    voice = ctx.author.voice
    if not voice:
        return await ctx.respond("❌ Сначала зайди в голосовой канал!", ephemeral=True)

    vc = await voice.channel.connect()
    connections[ctx.guild.id] = vc
    vc.start_recording(discord.sinks.WaveSink(), once_done, ctx.channel)
    await ctx.respond("🔴 **Запись пошла!** Чтобы остановить и получить файл, введи `/stop`.")

@bot.slash_command(name="stop", description="Остановить запись и отправить аудио")
async def stop_recording(ctx: discord.ApplicationContext):
    if ctx.guild.id in connections:
        vc = connections[ctx.guild.id]
        vc.stop_recording()
        del connections[ctx.guild.id]
        await ctx.respond("⏹️ Останавливаю запись и сохраняю звук...")
    else:
        await ctx.respond("❌ Бот сейчас ничего не записывает.", ephemeral=True)

bot.run(TOKEN)


