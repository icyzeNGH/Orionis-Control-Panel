import discord
from discord.ext import commands
import asyncio
import os
import sqlite3
from datetime import datetime, timedelta
from dotenv import load_dotenv

# Загрузка токена из .env (если используется)
load_dotenv()
TOKEN = os.getenv("DISCORD_TOKEN")
if not TOKEN:
    raise ValueError("DISCORD_TOKEN не установлен в переменных окружения!")

# Настройки
PREFIX = "!"
intents = discord.Intents.default()
intents.message_content = True
intents.members = True

# Отключаем встроенную команду help, чтобы не конфликтовать
bot = commands.Bot(command_prefix=PREFIX, intents=intents, help_command=None)

# Подключение к SQLite (разрешаем доступ из разных потоков)
conn = sqlite3.connect("warns.db", check_same_thread=False)
c = conn.cursor()
c.execute("""CREATE TABLE IF NOT EXISTS warns (guild_id INTEGER, user_id INTEGER, warns INTEGER)""")
c.execute("""CREATE TABLE IF NOT EXISTS tempbans (guild_id INTEGER, user_id INTEGER, unban_at TEXT)""")
c.execute("""CREATE TABLE IF NOT EXISTS bot_admins (guild_id INTEGER, user_id INTEGER)""")
# Добавляем индексы для ускорения запросов
c.execute("CREATE INDEX IF NOT EXISTS idx_warns_guild_user ON warns (guild_id, user_id)")
c.execute("CREATE INDEX IF NOT EXISTS idx_tempbans_guild_user ON tempbans (guild_id, user_id)")
c.execute("CREATE INDEX IF NOT EXISTS idx_bot_admins_guild_user ON bot_admins (guild_id, user_id)")
conn.commit()

# Executor для синхронных БД операций
import concurrent.futures
executor = concurrent.futures.ThreadPoolExecutor(max_workers=10)

# Антиспам
SPAM_WINDOW = 3.0
SPAM_THRESHOLD = 6
user_messages = {}

import time

# Декоратор для измерения времени выполнения команд
def time_command(func):
    async def wrapper(ctx, *args, **kwargs):
        start = time.time()
        result = await func(ctx, *args, **kwargs)
        end = time.time()
        print(f"Команда {ctx.command.name} выполнена за {end - start:.2f} секунд")
        return result
    return wrapper

# Применяем ко всем командам
for command in bot.commands:
    command.callback = time_command(command.callback)

def now_iso():
    return datetime.utcnow().isoformat(timespec="seconds") + "Z"

# Функция добавления предупреждения (асинхронная)
async def add_warn(guild_id: int, user_id: int) -> int:
    loop = asyncio.get_event_loop()
    try:
        result = await loop.run_in_executor(executor, _add_warn_sync, guild_id, user_id)
        return result
    except Exception:
        print("Ошибка при работе с БД предупреждений", exc_info=True)
        return 1

def _add_warn_sync(guild_id: int, user_id: int) -> int:
    c.execute("SELECT warns FROM warns WHERE guild_id=? AND user_id=?", (guild_id, user_id))
    row = c.fetchone()
    if row:
        new = row[0] + 1
        c.execute("UPDATE warns SET warns=? WHERE guild_id=? AND user_id=?", (new, guild_id, user_id))
    else:
        new = 1
        c.execute("INSERT INTO warns VALUES (?,?,?)", (guild_id, user_id, new))
    conn.commit()
    return new

@bot.event
async def on_ready():
    print(f"Бот запущен как {bot.user}")
    await bot.change_presence(activity=discord.Activity(type=discord.ActivityType.watching, name="💜Следит за порядком на сервере"))
    await load_pending_tempbans()

@bot.event
async def on_command_error(ctx: commands.Context, error):
    if isinstance(error, commands.CheckFailure):
        await ctx.send("Только администраторы могут использовать команды этого бота.")
    elif isinstance(error, commands.BadArgument):
        await ctx.send("Неверные аргументы команды. Проверьте синтаксис и попробуйте снова.")
    elif isinstance(error, commands.MissingRequiredArgument):
        await ctx.send("Не хватает аргументов. Используйте команду с правильными параметрами.")
    else:
        raise error

PINK_COLOR = discord.Color.from_rgb(255, 105, 180)

@bot.event
async def on_message(message: discord.Message):
    start = time.time()
    if message.author.bot:
        return

    # Антиспам: считаем сообщения за последние SPAM_WINDOW секунд
    now = asyncio.get_event_loop().time()
    key = (message.guild.id if message.guild else 0, message.author.id)
    lst = user_messages.get(key, [])
    lst = [t for t in lst if now - t < SPAM_WINDOW]
    lst.append(now)
    user_messages[key] = lst

    if len(lst) > SPAM_THRESHOLD:
        try:
            await message.delete()
        except Exception:
            pass  # если не удалось удалить — продолжаем

        warns = await add_warn(message.guild.id if message.guild else 0, message.author.id)
        content_preview = (message.content or "")[:1024]

        embed = discord.Embed(
            title="Предупреждение за спам",
            description=f"{message.author.mention} — обнаружен спам. Выдано предупреждение #{warns}.",
            color=PINK_COLOR,
            timestamp=datetime.utcnow()
        )
        embed.add_field(name="Канал", value=message.channel.mention if message.channel else "DM", inline=True)
        embed.add_field(name="Сообщение", value=content_preview or "Содержимое недоступно", inline=False)

        try:
            await message.channel.send(embed=embed)
        except Exception:
            # если отправка в канал не удалась, пробуем в лс модератору (необязательно)
            print("Не удалось отправить embed в канал")

        if warns >= 3 and message.guild:
            try:
                await message.guild.kick(message.author, reason="Много предупреждений за спам")
                embed_kick = discord.Embed(
                    title="Пользователь кикнут",
                    description=f"{message.author.mention} кикнут за повторный спам.",
                    color=PINK_COLOR,
                    timestamp=datetime.utcnow()
                )
                embed_kick.add_field(name="Причина", value="Много предупреждений за спам", inline=False)
                await message.channel.send(embed=embed_kick)
            except Exception:
                await message.channel.send("Не удалось кикнуть пользователя. Проверьте права бота.")
        end = time.time()
        print(f"Обработка спама заняла {end - start:.2f} секунд")
        return

    await bot.process_commands(message)
    end = time.time()
    if message.content.startswith(PREFIX):
        print(f"Обработка команды заняла {end - start:.2f} секунд")

async def is_bot_admin(guild_id: int, user_id: int) -> bool:
    loop = asyncio.get_event_loop()
    result = await loop.run_in_executor(executor, _is_bot_admin_sync, guild_id, user_id)
    return result

def _is_bot_admin_sync(guild_id: int, user_id: int) -> bool:
    c.execute("SELECT 1 FROM bot_admins WHERE guild_id=? AND user_id=? LIMIT 1", (guild_id, user_id))
    return c.fetchone() is not None

# Проверка прав администратора
def admin_only():
    async def predicate(ctx):
        if not ctx.guild:
            return False
        if ctx.author.guild_permissions.administrator:
            return True
        return await is_bot_admin(ctx.guild.id, ctx.author.id)
    return commands.check(predicate)

# Создаём роль Muted и выставляем права (оптимизировано)
async def ensure_muted_role(guild: discord.Guild) -> discord.Role:
    role = discord.utils.get(guild.roles, name="Muted")
    if not role:
        role = await guild.create_role(name="Muted", reason="Роль для заглушения пользователей")
        # Устанавливаем разрешения только при создании роли
        for ch in guild.channels:
            try:
                # Для текстовых каналов запрет на отправку сообщений и добавление реакций
                await ch.set_permissions(role, send_messages=False, add_reactions=False, speak=False)
            except Exception:
                pass
    return role

async def schedule_unban_task(guild_id: int, user_id: int, delay_seconds: float):
    await asyncio.sleep(max(0, delay_seconds))
    guild = bot.get_guild(guild_id)
    if not guild:
        return

    try:
        user = await bot.fetch_user(user_id)
        await guild.unban(user, reason="Истёк временный бан")
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(executor, _delete_tempban_sync, guild_id, user_id)
        if guild.system_channel and guild.system_channel.permissions_for(guild.me).send_messages:
            embed = discord.Embed(
                title="Временный бан снят",
                description=f"Пользователь {user} был автоматически разбанен.",
                color=PINK_COLOR,
                timestamp=datetime.utcnow()
            )
            await guild.system_channel.send(embed=embed)
    except Exception:
        c.execute("DELETE FROM tempbans WHERE guild_id=? AND user_id=?", (guild_id, user_id))
        conn.commit()

async def load_pending_tempbans():
    loop = asyncio.get_event_loop()
    rows = await loop.run_in_executor(executor, _load_tempbans_sync)
    for guild_id, user_id, unban_at in rows:
        try:
            unban_time = datetime.fromisoformat(unban_at)
        except Exception:
            continue
        delay = (unban_time - datetime.utcnow()).total_seconds()
        if delay > 0:
            asyncio.create_task(schedule_unban_task(guild_id, user_id, delay))

def _load_tempbans_sync():
    c.execute("SELECT guild_id, user_id, unban_at FROM tempbans")
    return c.fetchall()

def _insert_tempban_sync(guild_id, user_id, unban_at):
    c.execute("INSERT INTO tempbans VALUES (?,?,?)", (guild_id, user_id, unban_at))
    conn.commit()

def _delete_tempban_sync(guild_id, user_id):
    c.execute("DELETE FROM tempbans WHERE guild_id=? AND user_id=?", (guild_id, user_id))
    conn.commit()

def _delete_warns_sync(guild_id, user_id):
    c.execute("DELETE FROM warns WHERE guild_id=? AND user_id=?", (guild_id, user_id))
    conn.commit()

def _insert_admin_sync(guild_id, user_id):
    c.execute("INSERT INTO bot_admins VALUES (?,?)", (guild_id, user_id))
    conn.commit()

def _delete_admin_sync(guild_id, user_id):
    c.execute("DELETE FROM bot_admins WHERE guild_id=? AND user_id=?", (guild_id, user_id))
    conn.commit()

def _list_admins_sync(guild_id):
    c.execute("SELECT user_id FROM bot_admins WHERE guild_id=?", (guild_id,))
    return c.fetchall()

@bot.command(name="mute")
@admin_only()
async def mute(ctx: commands.Context, member: discord.Member, minutes: int = 10, *, reason: str = "Нарушение"):
    role = await ensure_muted_role(ctx.guild)
    try:
        await member.add_roles(role, reason=reason)
    except Exception:
        await ctx.send("Не удалось выдать роль Muted. Проверьте права бота.")
        return

    embed = discord.Embed(
        title="Пользователь заглушён",
        description=f"{member.mention} заглушён на {minutes} минут.",
        color=PINK_COLOR,
        timestamp=datetime.utcnow()
    )
    embed.add_field(name="Администратор", value=ctx.author.mention, inline=True)
    embed.add_field(name="Причина", value=reason, inline=True)
    embed.set_footer(text=f"ID пользователя: {member.id}")
    await ctx.send(embed=embed)

    # Асинхронный таймер для снятия роли
    await asyncio.sleep(max(0, minutes) * 60)

    try:
        await member.remove_roles(role, reason="Истёк срок мута")
        embed_unmute = discord.Embed(
            title="Пользователь размьючен",
            description=f"{member.mention} размьючен.",
            color=PINK_COLOR,
            timestamp=datetime.utcnow()
        )
        await ctx.send(embed=embed_unmute)
    except Exception:
        await ctx.send("Не удалось снять роль Muted. Проверьте права бота.")

@bot.command(name="ban")
@admin_only()
async def ban(ctx: commands.Context, member: discord.Member, *, reason: str = "Нарушение"):
    try:
        await member.ban(reason=reason)
    except Exception:
        await ctx.send("Не удалось забанить пользователя. Проверьте права бота.")
        return

    embed = discord.Embed(
        title="Пользователь забанен",
        description=f"{member.mention} забанен.",
        color=PINK_COLOR,
        timestamp=datetime.utcnow()
    )
    embed.add_field(name="Администратор", value=ctx.author.mention, inline=True)
    embed.add_field(name="Причина", value=reason, inline=True)
    embed.set_footer(text=f"ID пользователя: {member.id}")
    await ctx.send(embed=embed)

@bot.command(name="kick")
@admin_only()
async def kick(ctx: commands.Context, member: discord.Member, *, reason: str = "Нарушение"):
    try:
        await member.kick(reason=reason)
    except Exception:
        await ctx.send("Не удалось кикнуть пользователя. Проверьте права бота.")
        return

    embed = discord.Embed(
        title="Пользователь кикнут",
        description=f"{member.mention} кикнут.",
        color=PINK_COLOR,
        timestamp=datetime.utcnow()
    )
    embed.add_field(name="Администратор", value=ctx.author.mention, inline=True)
    embed.add_field(name="Причина", value=reason, inline=True)
    embed.set_footer(text=f"ID пользователя: {member.id}")
    await ctx.send(embed=embed)

@bot.command(name="warn")
@admin_only()
async def warn(ctx: commands.Context, member: discord.Member, *, reason: str = "Нарушение"):
    warns = await add_warn(ctx.guild.id, member.id)
    embed = discord.Embed(
        title="Выдано предупреждение",
        description=f"{member.mention} получил предупреждение #{warns}.",
        color=PINK_COLOR,
        timestamp=datetime.utcnow()
    )
    embed.add_field(name="Администратор", value=ctx.author.mention, inline=True)
    embed.add_field(name="Причина", value=reason, inline=True)
    await ctx.send(embed=embed)
    if warns >= 3:
        try:
            await ctx.guild.kick(member, reason="Накоплено предупреждений")
            embed_kick = discord.Embed(
                title="Пользователь кикнут",
                description=f"{member.mention} кикнут за накопленные предупреждения.",
                color=PINK_COLOR,
                timestamp=datetime.utcnow()
            )
            await ctx.send(embed=embed_kick)
        except Exception:
            await ctx.send("Не удалось кикнуть пользователя после предупреждений.")

@bot.command(name="tempban")
@admin_only()
async def tempban(ctx: commands.Context, member: discord.Member, minutes: int, *, reason: str = "Временный бан"):
    if minutes <= 0:
        await ctx.send("Время временного бана должно быть больше 0.")
        return

    try:
        await member.ban(reason=reason)
    except Exception:
        await ctx.send("Не удалось забанить пользователя. Проверьте права бота.")
        return

    unban_time = datetime.utcnow() + timedelta(minutes=minutes)
    loop = asyncio.get_event_loop()
    await loop.run_in_executor(executor, _insert_tempban_sync, ctx.guild.id, member.id, unban_time.isoformat())
    asyncio.create_task(schedule_unban_task(ctx.guild.id, member.id, minutes * 60))

    embed = discord.Embed(
        title="Пользователь временно забанен",
        description=f"{member.mention} забанен на {minutes} минут.",
        color=PINK_COLOR,
        timestamp=datetime.utcnow()
    )
    embed.add_field(name="Администратор", value=ctx.author.mention, inline=True)
    embed.add_field(name="Причина", value=reason, inline=True)
    embed.add_field(name="Разбан", value=unban_time.strftime("%Y-%m-%d %H:%M UTC"), inline=False)
    await ctx.send(embed=embed)

@bot.command(name="unban")
@admin_only()
async def unban(ctx: commands.Context, user: discord.User, *, reason: str = "Разбан"):
    try:
        await ctx.guild.unban(user, reason=reason)
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(executor, _delete_tempban_sync, ctx.guild.id, user.id)
    except discord.NotFound:
        await ctx.send("Пользователь не найден в списке забаненных.")
        return
    except Exception:
        await ctx.send("Не удалось разбанить пользователя. Проверьте права бота.")
        return

    embed = discord.Embed(
        title="Пользователь разбанен",
        description=f"Пользователь {user} был разбанен.",
        color=PINK_COLOR,
        timestamp=datetime.utcnow()
    )
    embed.add_field(name="Администратор", value=ctx.author.mention, inline=True)
    embed.add_field(name="Причина", value=reason, inline=True)
    await ctx.send(embed=embed)

@bot.command(name="unmute")
@admin_only()
async def unmute(ctx: commands.Context, member: discord.Member, *, reason: str = "Снят мут"):
    role = discord.utils.get(ctx.guild.roles, name="Muted")
    if not role or role not in member.roles:
        await ctx.send("Пользователь не заглушён.")
        return

    try:
        await member.remove_roles(role, reason=reason)
    except Exception:
        await ctx.send("Не удалось снять роль Muted. Проверьте права бота.")
        return

    embed = discord.Embed(
        title="Пользователь размьючен",
        description=f"{member.mention} больше не заглушён.",
        color=PINK_COLOR,
        timestamp=datetime.utcnow()
    )
    embed.add_field(name="Администратор", value=ctx.author.mention, inline=True)
    embed.add_field(name="Причина", value=reason, inline=True)
    await ctx.send(embed=embed)

@bot.command(name="resetwarns", aliases=["unwarn", "clearwarns"])
@admin_only()
async def reset_warns(ctx: commands.Context, member: discord.Member):
    loop = asyncio.get_event_loop()
    await loop.run_in_executor(executor, _delete_warns_sync, ctx.guild.id, member.id)
    embed = discord.Embed(
        title="Предупреждения сняты",
        description=f"У пользователя {member.mention} обнулены предупреждения.",
        color=PINK_COLOR,
        timestamp=datetime.utcnow()
    )
    embed.add_field(name="Администратор", value=ctx.author.mention, inline=True)
    await ctx.send(embed=embed)

@bot.command(name="addadmin")
@admin_only()
async def add_admin(ctx: commands.Context, member: discord.Member):
    if await is_bot_admin(ctx.guild.id, member.id):
        await ctx.send(f"{member.mention} уже имеет права администратора бота.")
        return
    loop = asyncio.get_event_loop()
    await loop.run_in_executor(executor, _insert_admin_sync, ctx.guild.id, member.id)
    embed = discord.Embed(
        title="Администратор бота добавлен",
        description=f"{member.mention} теперь может использовать команды бота.",
        color=PINK_COLOR,
        timestamp=datetime.utcnow()
    )
    embed.add_field(name="Добавлено админом", value=ctx.author.mention, inline=True)
    await ctx.send(embed=embed)

@bot.command(name="removeadmin")
@admin_only()
async def remove_admin(ctx: commands.Context, member: discord.Member):
    if not await is_bot_admin(ctx.guild.id, member.id):
        await ctx.send(f"{member.mention} не является администратором бота.")
        return
    loop = asyncio.get_event_loop()
    await loop.run_in_executor(executor, _delete_admin_sync, ctx.guild.id, member.id)
    embed = discord.Embed(
        title="Администратор бота удалён",
        description=f"У {member.mention} больше нет прав администратора бота.",
        color=PINK_COLOR,
        timestamp=datetime.utcnow()
    )
    embed.add_field(name="Удалено админом", value=ctx.author.mention, inline=True)
    await ctx.send(embed=embed)

@bot.command(name="admins")
@admin_only()
async def list_admins(ctx: commands.Context):
    loop = asyncio.get_event_loop()
    rows = await loop.run_in_executor(executor, _list_admins_sync, ctx.guild.id)
    if not rows:
        await ctx.send("Список администраторов бота пуст.")
        return
    mentions = []
    for (user_id,) in rows:
        member = ctx.guild.get_member(user_id)
        mentions.append(member.mention if member else f"<@{user_id}>")
    embed = discord.Embed(
        title="Администраторы бота",
        description="\n".join(mentions),
        color=PINK_COLOR,
        timestamp=datetime.utcnow()
    )
    embed.set_footer(text="Discord администраторы также имеют доступ к командам бота.")
    await ctx.send(embed=embed)

@bot.command(name="clear")
@admin_only()
async def clear(ctx: commands.Context, amount: int = 10):
    # Удаляем сообщения (limit включает команду, поэтому +1)
    try:
        deleted = await ctx.channel.purge(limit=amount + 1)
        msg = await ctx.send(f"Удалено {len(deleted)-1} сообщений.")
        await asyncio.sleep(5)
        await msg.delete()
    except Exception:
        await ctx.send("Не удалось удалить сообщения. Проверьте права бота.")

@bot.command(name="help")
@admin_only()
async def help_cmd(ctx: commands.Context):
    """
    Отправляет Embed с описанием всех команд для Администратора/модерации.
    """
    embed = discord.Embed(
        title="Справка по командам модерации",
        description="Список доступных команд и примеры использования.",
        color=PINK_COLOR,
        timestamp=datetime.utcnow()
    )

    embed.add_field(
        name="!mute @пользователь [минуты] [причина]",
        value="Заглушает участника на указанное время.",
        inline=False
    )
    embed.add_field(
        name="!ban @пользователь [причина]",
        value="Блокирует участника на сервере.",
        inline=False
    )
    embed.add_field(
        name="!tempban @пользователь [минуты] [причина]",
        value="Временно блокирует участника на указанное время.",
        inline=False
    )
    embed.add_field(
        name="!unban @пользователь",
        value="Снимает бан с пользователя.",
        inline=False
    )
    embed.add_field(
        name="!kick @пользователь [причина]",
        value="Выгоняет участника с сервера.",
        inline=False
    )
    embed.add_field(
        name="!addadmin @пользователь",
        value="Выдаёт права администратора бота участнику.",
        inline=False
    )
    embed.add_field(
        name="!removeadmin @пользователь",
        value="Лишает пользователя прав администратора бота.",
        inline=False
    )
    embed.add_field(
        name="!admins",
        value="Показывает список администраторов бота.",
        inline=False
    )
    embed.add_field(
        name="!unmute @пользователь",
        value="Снимает мут с участника.",
        inline=False
    )
    embed.add_field(
        name="!warn @пользователь [причина]",
        value="Выдаёт предупреждение участнику.",
        inline=False
    )
    embed.add_field(
        name="!resetwarns @пользователь",
        value="Сбрасывает предупреждения пользователя.",
        inline=False
    )
    embed.add_field(
        name="!clear [количество]",
        value="Удаляет указанное число сообщений.",
        inline=False
    )
    await ctx.send(embed=embed)

if __name__ == "__main__":
    bot.run(TOKEN)
