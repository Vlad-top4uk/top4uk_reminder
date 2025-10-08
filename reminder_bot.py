import logging
import sqlite3
from datetime import datetime, timedelta
from telegram import Update, ReplyKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, MessageHandler, filters, ContextTypes, ConversationHandler
)
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.date import DateTrigger
from apscheduler.triggers.cron import CronTrigger

# Стани для ConversationHandler
TEXT, DATE_TIME, REPEAT = range(3)

# Логування
logging.basicConfig(format='%(asctime)s - %(name)s - %(levelname)s - %(message)s', level=logging.INFO)
logger = logging.getLogger(__name__)


# Ініціалізація БД
def init_db():
    conn = sqlite3.connect('reminders.db')
    cursor = conn.cursor()
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS reminders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            text TEXT NOT NULL,
            datetime TEXT NOT NULL,
            repeat_daily BOOLEAN NOT NULL DEFAULT 0
        )
    ''')
    conn.commit()
    conn.close()


# Додавання нагадування
async def add_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.message.reply_text('Введи текст нагадування:')
    return TEXT


async def add_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data['text'] = update.message.text
    await update.message.reply_text('Введи дату і час (формат: YYYY-MM-DD HH:MM):')
    return DATE_TIME


async def add_datetime(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    try:
        dt = datetime.strptime(update.message.text, '%Y-%m-%d %H:%M')
        if dt < datetime.now():
            await update.message.reply_text('Дата/час у минулому! Введи нову:')
            return DATE_TIME
        context.user_data['datetime'] = dt
        markup = ReplyKeyboardMarkup([['Так', 'Ні']], one_time_keyboard=True)
        await update.message.reply_text('Повторювати щодня?', reply_markup=markup)
        return REPEAT
    except ValueError:
        await update.message.reply_text('Невірний формат! Спробуй: 2025-10-15 14:30')
        return DATE_TIME


async def add_repeat(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    repeat = update.message.text == 'Так'
    user_id = update.effective_user.id
    text = context.user_data['text']
    dt = context.user_data['datetime']

    conn = sqlite3.connect('reminders.db')
    cursor = conn.cursor()
    cursor.execute('INSERT INTO reminders (user_id, text, datetime, repeat_daily) VALUES (?, ?, ?, ?)',
                   (user_id, text, dt.isoformat(), repeat))
    reminder_id = cursor.lastrowid
    conn.commit()
    conn.close()

    # Плануємо job
    if repeat:
        trigger = CronTrigger(hour=dt.hour, minute=dt.minute, timezone='Europe/Kiev')  # Зміни timezone якщо потрібно
        context.application.job_queue.run_repeating(send_reminder, interval=timedelta(days=1), first=dt,
                                                    data={'reminder_id': reminder_id, 'user_id': user_id},
                                                    name=f'repeat_{reminder_id}')
    else:
        trigger = DateTrigger(run_date=dt)
        context.application.job_queue.run_once(send_reminder, when=dt,
                                               data={'reminder_id': reminder_id, 'user_id': user_id},
                                               name=f'once_{reminder_id}')

    await update.message.reply_text(
        f'Нагадування додано! ID: {reminder_id}\nТекст: {text}\nЧас: {dt.strftime("%Y-%m-%d %H:%M")}\nПовтор: {"Так" if repeat else "Ні"}')
    return ConversationHandler.END


async def add_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.message.reply_text('Додавання скасовано.')
    return ConversationHandler.END


# Відправка нагадування
async def send_reminder(context: ContextTypes.DEFAULT_TYPE):
    job = context.job
    reminder_id = job.data['reminder_id']
    user_id = job.data['user_id']

    conn = sqlite3.connect('reminders.db')
    cursor = conn.cursor()
    cursor.execute('SELECT text FROM reminders WHERE id = ?', (reminder_id,))
    result = cursor.fetchone()
    conn.close()

    if result:
        await context.bot.send_message(chat_id=user_id, text=f'⏰ Нагадування! {result[0]}')
        # Для одноразового — видаляємо job і запис
        if 'once' in job.name:
            context.application.job_queue.remove_job(job.name)
            conn = sqlite3.connect('reminders.db')
            cursor = conn.cursor()
            cursor.execute('DELETE FROM reminders WHERE id = ?', (reminder_id,))
            conn.commit()
            conn.close()


# Список нагадувань
async def list_reminders(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    conn = sqlite3.connect('reminders.db')
    cursor = conn.cursor()
    cursor.execute('SELECT id, text, datetime, repeat_daily FROM reminders WHERE user_id = ? ORDER BY datetime',
                   (user_id,))
    reminders = cursor.fetchall()
    conn.close()

    if not reminders:
        await update.message.reply_text('Немає нагадувань.')
        return

    msg = 'Твої нагадування:\n'
    for rem in reminders:
        dt = datetime.fromisoformat(rem[2])
        repeat = ' (щоденно)' if rem[3] else ''
        msg += f'ID {rem[0]}: {rem[1]}\nЧас: {dt.strftime("%d.%m.%Y %H:%M")}{repeat}\n\n'
    await update.message.reply_text(msg)


# Редагування (спрощене: спочатку список, потім /edit <id> <поле> <значення>)
async def edit_reminder(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if len(context.args) < 3:
        await update.message.reply_text('Використання: /edit <id> <поле> <значення>\nПоля: text, datetime')
        return

    reminder_id = int(context.args[0])
    field = context.args[1]
    value = ' '.join(context.args[2:])
    user_id = update.effective_user.id

    if field not in ['text', 'datetime']:
        await update.message.reply_text('Невірне поле! text або datetime.')
        return

    conn = sqlite3.connect('reminders.db')
    cursor = conn.cursor()
    cursor.execute('SELECT * FROM reminders WHERE id = ? AND user_id = ?', (reminder_id, user_id))
    if not cursor.fetchone():
        await update.message.reply_text('Нагадування не знайдено.')
        conn.close()
        return

    if field == 'datetime':
        try:
            new_dt = datetime.strptime(value, '%Y-%m-%d %H:%M')
            cursor.execute('UPDATE reminders SET datetime = ? WHERE id = ?', (new_dt.isoformat(), reminder_id))
        except ValueError:
            await update.message.reply_text('Невірний формат дати!')
            conn.close()
            return
    else:
        cursor.execute('UPDATE reminders SET text = ? WHERE id = ?', (value, reminder_id))

    conn.commit()
    conn.close()
    await update.message.reply_text(f'Оновлено {field} для ID {reminder_id}.')


# Видалення
async def delete_reminder(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text('Використання: /delete <id>')
        return
    reminder_id = int(context.args[0])
    user_id = update.effective_user.id

    conn = sqlite3.connect('reminders.db')
    cursor = conn.cursor()
    cursor.execute('DELETE FROM reminders WHERE id = ? AND user_id = ?', (reminder_id, user_id))
    if cursor.rowcount == 0:
        await update.message.reply_text('Не знайдено.')
    else:
        # Видаляємо job
        context.application.job_queue.remove_job(f'repeat_{reminder_id}', not_found_ok=True)
        context.application.job_queue.remove_job(f'once_{reminder_id}', not_found_ok=True)
        conn.commit()
        await update.message.reply_text(f'Видалено ID {reminder_id}.')
    conn.close()


# Start
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        'Привіт! Я бот для нагадувань.\nКоманди: /add, /list, /edit <id> <поле> <значення>, /delete <id>')


def main() -> None:
    init_db()
    application = Application.builder().token('8229743712:AAHAVsvdwbIX5c1X-8KrVN5Lvz2BDMFuGC4').build()

    # Conversation для додавання
    conv_handler = ConversationHandler(
        entry_points=[CommandHandler('add', add_start)],
        states={
            TEXT: [MessageHandler(filters.TEXT & ~filters.COMMAND, add_text)],
            DATE_TIME: [MessageHandler(filters.TEXT & ~filters.COMMAND, add_datetime)],
            REPEAT: [MessageHandler(filters.TEXT & ~filters.COMMAND, add_repeat)]
        },
        fallbacks=[CommandHandler('cancel', add_cancel)],
    )

    application.add_handler(conv_handler)
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("list", list_reminders))
    application.add_handler(CommandHandler("edit", edit_reminder))
    application.add_handler(CommandHandler("delete", delete_reminder))

    # Запуск scheduler (використовуємо job_queue бота для простоти)
    application.job_queue.start()

    application.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == '__main__':
    main()