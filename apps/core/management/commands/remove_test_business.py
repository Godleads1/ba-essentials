from django.core.management.base import BaseCommand, CommandError

from apps.core import client_cleanup

CONFIRM = "remove-these-businesses"


class Command(BaseCommand):
    help = (
        "Remove particular test businesses by their short name (slug), with their requests, files "
        "and invoices, and any client account that belongs to no other business. Refuses a business "
        "that has paid real money or is under a legal hold. With no names it lists the client "
        "businesses; without --confirm it only shows what would be removed."
    )

    def add_arguments(self, parser):
        parser.add_argument("slugs", nargs="*", help="Short names of the businesses, e.g. ade-clothe")
        parser.add_argument("--confirm", default="",
                            help=f"Type {CONFIRM} to actually delete. Leave it out for a dry run.")

    def handle(self, *args, **options):
        if not options["slugs"]:
            return self._list()
        commit = options["confirm"] == CONFIRM
        if options["confirm"] and not commit:
            raise CommandError(f"To delete, pass exactly --confirm {CONFIRM}. Nothing was changed.")
        try:
            result = client_cleanup.run(commit=commit, slugs=options["slugs"])
        except client_cleanup.Refused as refusal:
            raise CommandError(str(refusal)) from refusal
        heading = "REMOVED" if commit else "DRY RUN: nothing changed. This would remove"
        self.stdout.write(f"{heading}: {', '.join(result['names'])} ({result['businesses']} businesses), "
                          f"{result['people']} client accounts, {result['files']} stored files.")
        for label, n in result["counts"].items():
            if n:
                self.stdout.write(f"  {label}: {n}")
        if not commit:
            self.stdout.write(f"To delete, run again with: --confirm {CONFIRM}")
        else:
            self.stdout.write(self.style.SUCCESS("Done."))

    def _list(self):
        from apps.organizations.models import Membership, Organization

        self.stdout.write("Client businesses (short name | business | owner email | created):")
        for org in Organization.objects.order_by("created_at"):
            owner = Membership.objects.filter(organization=org, role="owner").select_related("user").first()
            email = owner.user.email if owner else "-"
            self.stdout.write(f"  {org.slug} | {org.name} | {email} | {org.created_at:%Y-%m-%d}")
        self.stdout.write("Then: python manage.py remove_test_business <short name> [<short name> ...]")
