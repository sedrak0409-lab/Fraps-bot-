async def active(ctx):
    if not await allowed(ctx):
        return
    s = sessions.get(ctx.guild.id)
    if not s:
        await ctx.respond("Запись не запущена.", ephemeral=True)
    elif s.ending or not s.sink:
        await ctx.respond("Идёт подключение или завершение записи.", ephemeral=True)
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


@bot.slash_command(name="pause", description="Приостановить запись. Лимит времени продолжит идти")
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
    line = f"{duration(s.sink.elapsed())} · {api.utils.escape_markdown(label)}"
    s.marks.append(line)
    await ctx.respond(f"Метка добавлена — {line}", ephemeral=True)


@bot.slash_command(name="rec_status", description="Проверить время, приём аудио и состояние записи")
async def status(ctx):
    if not await allowed(ctx):
        return
    s = sessions.get(ctx.guild.id)
    if not s:
        text = "Активной записи нет. Для запуска — /rec."
    elif s.ending:
        text = "Запись остановлена. Идёт обработка."
    elif not s.sink:
        text = "Подключаюсь к голосовому каналу."
    else:
        remaining = s.seconds - (time.monotonic() - s.sink.started)
        text = (
            f"{board(s)}\nВ записи {duration(s.sink.elapsed())} · до автоостановки {duration(remaining)}"
            f"\nИсточников аудио — {len(s.sink.people)} · меток — {len(s.marks)}"
            f" · пропущено пакетов — {s.sink.drops}"
        )
        if not s.sink.mixer.audible:
            text += "\n⚠️ Пока нет звука. Попросите участника сказать несколько слов."
    await ctx.respond(text, ephemeral=True)


@bot.slash_command(
    name="rec_check", description="Проверить подключение, канал логов и кодировщик без записи"
)
async def check(ctx):
    if not await allowed(ctx):
        return
    await ctx.defer(ephemeral=True)
    lines = [f"{PLATFORM} · {api.__version__} · максимум {MAX_MINUTES} мин."]
    try:
        await destination(ctx.guild)
        lines.append("✓ Доступ к логам и отправка вложений.")
    except SetupError as exc:
        lines.append(str(exc))
    except Exception:
        log.exception("Проверка логов")
        lines.append("Канал логов недоступен. Проверьте LOG_CHANNEL_ID.")
    try:
        check_voice(ctx)
        lines.append("✓ Есть право подключения к вашему каналу.")
    except SetupError as exc:
        lines.append(str(exc))
    try:
        av.codec.Codec("libmp3lame", "w")
        with tempfile.TemporaryFile() as temp:
            temp.write(b"test")
        lines.append("✓ Кодировщик MP3 и временная папка доступны.")
    except Exception:
        log.exception("Проверка MP3")
        lines.append("Ошибка MP3 или временной папки.")
    lines.append("Команды — /rec, /rec_status, /mark, /pause, /resume, /stop, /cancel.")
    await ctx.followup.send("\n".join(lines), ephemeral=True)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    token = os.getenv("BOT_TOKEN", "").strip()
    if not token:
        raise SystemExit("Задайте BOT_TOKEN в переменных окружения.")
    log.info("Запуск %s %s", PLATFORM, api.__version__)
    bot.run(token)
