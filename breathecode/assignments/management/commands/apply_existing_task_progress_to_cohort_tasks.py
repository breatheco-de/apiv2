from django.contrib.auth.models import User
from django.core.management.base import BaseCommand, CommandError

from breathecode.admissions.models import Cohort, CohortUser
from breathecode.assignments.actions import apply_existing_task_progress, source_macro_done_task_keys
from breathecode.assignments.models import Task
from breathecode.assignments.tasks import ensure_cohort_user_tasks


class Command(BaseCommand):
    help = (
        "Create syllabus tasks that already have DONE on the source scope, then restore that "
        "progress on the target (same associated_slug + task_type). "
        "With --macro, sources are cohorts where the student has source_macro_cohort set "
        "(not DONE on the macro itself, not LearnPack telemetry). Untouched syllabus assets "
        "are not created. Provide exactly one of --from-cohort or --macro. "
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
                "Macro cohort id or slug. Sources are cohorts where the student has "
                "source_macro_cohort pointing at this macro."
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
            "tasks_created": 0,
            "copied": 0,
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
                f"{prefix}Done. targets={len(targets)} tasks_created={totals['tasks_created']} "
                f"copied={totals['copied']} unchanged={totals['unchanged']} "
                f"missing_on_target={totals['missing_on_target']}"
            )
        )

    def _heal_target(self, *, target, from_cohort, macro_cohort, user, dry_run, prefix):
        tasks_created = 0
        if not dry_run:
            cohort_users = CohortUser.objects.filter(cohort=target, role="STUDENT")
            if user:
                cohort_users = cohort_users.filter(user=user)
            for cohort_user in cohort_users.iterator():
                if from_cohort is not None:
                    only_keys = set(
                        Task.objects.filter(
                            user=cohort_user.user,
                            cohort=from_cohort,
                            task_status=Task.TaskStatus.DONE,
                        ).values_list("associated_slug", "task_type")
                    )
                else:
                    only_keys = source_macro_done_task_keys(
                        cohort_user.user,
                        macro_cohort,
                        exclude_cohort_id=target.id,
                    )
                tasks_created += ensure_cohort_user_tasks(cohort_user, only_keys=only_keys)
        else:
            self.stdout.write(
                f"{prefix}Would create progressed syllabus tasks for students in " f"{target.slug} ({target.id})"
            )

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
            "tasks_created": tasks_created,
            "copied": copied,
            "unchanged": unchanged,
            "missing_on_target": missing,
        }

    def _report_missing_on_target(self, *, target, from_cohort, macro_cohort, user, prefix: str) -> int:
        """DONE source tasks whose asset slug has no task row on the target cohort."""
        if from_cohort is not None:
            source_ids = {from_cohort.id}
        else:
            source_qs = CohortUser.objects.filter(source_macro_cohort_id=macro_cohort.id)
            if user is not None:
                source_qs = source_qs.filter(user=user)
            source_ids = set(source_qs.values_list("cohort_id", flat=True))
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
