import logging
from datetime import datetime
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
import pytz

logger = logging.getLogger(__name__)


def setup_scheduler(app, chat_id: int, timezone: str = "Asia/Tokyo"):
    tz        = pytz.timezone(timezone)
    scheduler = AsyncIOScheduler(timezone=tz)

    async def daily_email_scan():
        from bot import run_email_scan_and_notify
        await run_email_scan_and_notify(app, chat_id, silent_if_empty=True)
        logger.info("Daily Gmail scan completed.")

    async def morning_prompt():
        from bot import send_morning_digest
        await send_morning_digest(app, chat_id)
        logger.info("Morning digest sent.")

    async def evening_review():
        from bot import send_evening_review, send_habit_checkin, get_timezone
        tz_local = pytz.timezone(get_timezone())
        date     = datetime.now(tz_local).strftime("%Y-%m-%d")
        await send_evening_review(app, chat_id)
        await send_habit_checkin(app, chat_id, date)
        logger.info("Evening review + habit check-in sent.")

    async def weekly_summary():
        from bot import send_weekly_habit_summary
        await send_weekly_habit_summary(app, chat_id)
        logger.info("Weekly habit summary sent.")

    async def weekly_plan_proposal():
        from bot import send_weekly_plan_proposal
        await send_weekly_plan_proposal(app, chat_id)
        logger.info("Weekly plan proposal sent.")

    async def month_end_check():
        from bot import send_month_end_rewards
        await send_month_end_rewards(app, chat_id)
        logger.info("Month-end reward check sent.")

    scheduler.add_job(daily_email_scan,     CronTrigger(hour=8,  minute=15, timezone=tz), id="daily_email")
    scheduler.add_job(morning_prompt,       CronTrigger(hour=8,  minute=30, timezone=tz), id="morning")
    scheduler.add_job(evening_review,       CronTrigger(hour=21, minute=0,  timezone=tz), id="evening")
    scheduler.add_job(weekly_summary,       CronTrigger(day_of_week="sun", hour=20, minute=0,  timezone=tz), id="weekly")
    scheduler.add_job(weekly_plan_proposal, CronTrigger(day_of_week="sun", hour=20, minute=30, timezone=tz), id="weekly_plan")
    scheduler.add_job(month_end_check,      CronTrigger(day=1, hour=9, minute=0, timezone=tz), id="month_end")

    scheduler.start()
    logger.info(
        "Scheduler started (" + timezone + "): "
        "email 8:15am, morning 8:30am, evening 9pm, weekly habits Sun 8pm, weekly plan Sun 8:30pm"
    )
    return scheduler
