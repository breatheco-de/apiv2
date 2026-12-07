from django.contrib.auth.models import User
from django.core.management.base import BaseCommand, CommandError

from breathecode.admissions.models import Cohort
from breathecode.assignments.actions import apply_existing_task_progress, macro_related_cohort_ids
from breathecode.assignments.models import Task


class Command(BaseCommand):
    help = (
        "Diagnose and restore task progress on a target cohort from DONE tasks "
        "(same asset associated_slug + task_type), and from LearnPack telemetry for EXERCISE. "
        "Use after micros were swapped or syllabus versions changed and progress looks lost. "
        "Provide exactly one of --from-cohort (single source) or --macro (all related micros). "
        "If --macro matches the positional cohort, every current micro of that macro is healed. "
        "Dry-run by default; pass --apply to write changes."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "cohort",
            type=str,
            help=(
                "Target cohort id/slug to heal. With --macro, pass the macro slug/id to heal "
                "all of its current micro_cohorts, or pass a single micro to heal only that one."
            ),
        )
        parser.add_argument(
            "--from-cohort",
            type=str,
            default=None,
            help="Source cohort id or slug that still has DONE task progress",
        )
        parser.add_argument(
            "--macro",
            type=str,
            default=None,
            help=(
                "Macro cohort id or slug. Sources are that macro, its current micros, and any "
                "cohort where the student still has source_macro_cohort pointing at it."
            ),
        )
        parser.add_argument(
            "--user",
            type=str,
            default=None,
            help="Optional user id or email to limit the fix to one student",
        )
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Persist changes. Without this flag the command only reports what would change.",
        )

    def handle(self, *args, **options):
        dry_run = not options["apply"]
        user_key = options["user"]
        prefix = "DRY RUN: " if dry_run else ""

        from_key = options.get("from_cohort")
        macro_key = options.get("macro")
        if bool(from_key) == bool(macro_key):
            raise CommandError("Provide exactly one of --from-cohort or --macro")

        to_cohort = self._get_cohort(options["cohort"])
        from_cohort = self._get_cohort(from_key) if from_key else None
        macro_cohort = self._get_cohort(macro_key) if macro_key else None

        if from_cohort is not None and to_cohort.id == from_cohort.id:
            raise CommandError("cohort and --from-cohort must be different")

        user = self._get_user(user_key) if user_key else None

        if macro_cohort is not None and to_cohort.id == macro_cohort.id:
            targets = list(macro_cohort.micro_cohorts.order_by("id"))
            if not targets:
                raise CommandError(f"Macro '{macro_cohort.slug}' has no micro_cohorts")
        else:
            targets = [to_cohort]

        totals = {
            "copied": 0,
            "telemetry_done": 0,
            "telemetry_linked": 0,
            "unchanged": 0,
            "missing_on_target": 0,
        }

        for target in targets:
            stats = self._heal_target(
                target=target,
                from_cohort=from_cohort,
                macro_cohort=macro_cohort,
                user=user,
                dry_run=dry_run,
                prefix=prefix,
            )
            for key, value in stats.items():
                totals[key] += value

        self.stdout.write(
            self.style.SUCCESS(
                f"{prefix}Done. targets={len(targets)} copied={totals['copied']} "
                f"telemetry_done={totals['telemetry_done']} "
                f"telemetry_linked={totals['telemetry_linked']} unchanged={totals['unchanged']} "
                f"missing_on_target={totals['missing_on_target']}"
            )
        )

    def _heal_target(self, *, target, from_cohort, macro_cohort, user, dry_run, prefix):
        pending = Task.objects.filter(
            cohort=target,
            task_status=Task.TaskStatus.PENDING,
        ).select_related("user")
        if user:
            pending = pending.filter(user=user)

        if from_cohort is not None:
            scope = f"source {from_cohort.slug} ({from_cohort.id})"
        else:
            scope = f"macro {macro_cohort.slug} ({macro_cohort.id})"

        self.stdout.write(
            f"{prefix}Scanning {pending.count()} pending tasks in cohort {target.slug} ({target.id}) " f"using {scope}"
        )

        copied = 0
        telemetry_done = 0
        telemetry_linked = 0
        unchanged = 0

        for task in pending.iterator():
            _, action = apply_existing_task_progress(
                task,
                from_cohort=from_cohort,
                macro_cohort=macro_cohort,
                persist=not dry_run,
            )
            if dry_run and action != "unchanged":
                task.refresh_from_db()

            if action == "copied":
                copied += 1
                self.stdout.write(
                    f"{prefix}Task {task.id} user={task.user_id} type={task.task_type} "
                    f"slug={task.associated_slug} -> DONE (copied)"
                )
            elif action == "telemetry_done":
                telemetry_done += 1
                self.stdout.write(
                    f"{prefix}Task {task.id} user={task.user_id} type={task.task_type} "
                    f"slug={task.associated_slug} -> DONE (learnpack telemetry)"
                )
            elif action == "telemetry_linked":
                telemetry_linked += 1
                self.stdout.write(
                    f"{prefix}Task {task.id} user={task.user_id} type={task.task_type} "
                    f"slug={task.associated_slug} telemetry linked, still PENDING"
                )
            else:
                unchanged += 1

        missing = self._report_missing_on_target(
            target=target,
            from_cohort=from_cohort,
            macro_cohort=macro_cohort,
            user=user,
            prefix=prefix,
        )

        return {
            "copied": copied,
            "telemetry_done": telemetry_done,
            "telemetry_linked": telemetry_linked,
            "unchanged": unchanged,
            "missing_on_target": missing,
        }

    def _report_missing_on_target(self, *, target, from_cohort, macro_cohort, user, prefix: str) -> int:
        """DONE source tasks whose asset slug has no task row on the target cohort."""
        if from_cohort is not None:
            source_ids = {from_cohort.id}
        else:
            source_ids = macro_related_cohort_ids(macro_cohort, user=user)
            source_ids.discard(target.id)

        source_done = Task.objects.filter(
            cohort_id__in=source_ids,
            task_status=Task.TaskStatus.DONE,
        ).select_related("user")
        if user:
            source_done = source_done.filter(user=user)

        missing = 0
        seen = set()
        for source in source_done.iterator():
            key = (source.user_id, source.associated_slug, source.task_type)
            if key in seen:
                continue
            seen.add(key)
            exists = Task.objects.filter(
                user_id=source.user_id,
                cohort=target,
                associated_slug=source.associated_slug,
                task_type=source.task_type,
            ).exists()
            if exists:
                continue
            missing += 1
            self.stdout.write(
                f"{prefix}MISSING on target: user={source.user_id} type={source.task_type} "
                f"slug={source.associated_slug} (source task {source.id})"
            )
        return missing

    def _get_cohort(self, cohort_key: str) -> Cohort:
        if cohort_key.isdigit():
            cohort = Cohort.objects.filter(id=int(cohort_key)).first()
        else:
            cohort = Cohort.objects.filter(slug=cohort_key).first()

        if cohort is None:
            raise CommandError(f"Cohort not found: {cohort_key}")
        return cohort

    def _get_user(self, user_key: str) -> User:
        if user_key.isdigit():
            user = User.objects.filter(id=int(user_key)).first()
        else:
            user = User.objects.filter(email__iexact=user_key).first()

        if user is None:
            raise CommandError(f"User not found: {user_key}")
        return user
