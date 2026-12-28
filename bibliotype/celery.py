import os

from celery import Celery

# Set the default Django settings module for the 'celery' program.
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "bibliotype.settings")

# Create the Celery application
app = Celery("bibliotype")

# Using a string here means the worker doesn't have to serialize
# the configuration object to child processes.
# - namespace='CELERY' means all celery-related configuration keys
#   should have a `CELERY_` prefix.
app.config_from_object("django.conf:settings", namespace="CELERY")

# Load task modules from all registered Django apps.
app.autodiscover_tasks()


from celery.signals import (  # noqa: E402
    before_task_publish,
    celeryd_after_setup,
    task_failure,
    task_postrun,
    task_prerun,
)


@task_failure.connect
def _capture_task_failure(sender=None, task_id=None, exception=None, einfo=None, **kwargs):
    """Send unhandled Celery task exceptions to PostHog error tracking (production only).

    The web tier gets this from PostHogExceptionMiddleware; workers have no
    request cycle, so without this hook task crashes never reach PostHog.
    """
    # Imported here: this module loads before django.setup() finishes.
    from core.analytics.posthog_client import capture_exception, get_environment

    if get_environment() != "production":
        return
    try:
        capture_exception(
            distinct_id="system",
            exception=exception,
            context={"task_name": getattr(sender, "name", None), "task_id": task_id},
        )
    except Exception:
        # Tracking must never mask the original task failure.
        pass


# A task queued by a bulk run is itself bulk, including retries and the tasks it
# queues in turn. The tag travels as a message header rather than an argument so
# task signatures stay the same across a deploy.
@before_task_publish.connect
def _tag_bulk_task(headers=None, **kwargs):
    from core.analytics.posthog_client import is_bulk_run

    if headers is not None and is_bulk_run():
        headers["is_bulk"] = True


@task_prerun.connect
def _enter_bulk_task(task=None, **kwargs):
    from core.analytics.posthog_client import set_running_bulk_task

    set_running_bulk_task(bool(getattr(task.request, "is_bulk", False)))


@task_postrun.connect
def _leave_bulk_task(**kwargs):
    from core.analytics.posthog_client import set_running_bulk_task

    set_running_bulk_task(False)


@celeryd_after_setup.connect
def _assert_bulk_queue_consumed(sender, instance, **kwargs):
    """Hard-exit a worker that isn't consuming every enrichment queue.

    A worker started without the right -Q (e.g. a compose revert) would strand
    enrichment messages in Redis silently forever — no error, no consumer.
    Failing loudly at startup turns that into an immediately visible crash loop.
    """
    # Imported here: this module loads before django.setup() finishes.
    from core.dna_constants import ENRICHMENT_BULK_QUEUE, ENRICHMENT_QUEUE

    default_queue = instance.app.conf.task_default_queue  # "celery" unless overridden
    required = {default_queue, ENRICHMENT_QUEUE, ENRICHMENT_BULK_QUEUE}
    names = {q.name for q in instance.app.amqp.queues.consume_from.values()}
    if not required <= names:
        raise SystemExit(
            f"Worker is not consuming {sorted(required - names)} (got: {sorted(names)}). "
            f"Fix the -Q flag: celery -A bibliotype worker -Q {default_queue},{ENRICHMENT_QUEUE},{ENRICHMENT_BULK_QUEUE}"
        )
