"""All accounts, runs and groups are synthetic."""
from django.contrib.auth.models import Group
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from YSE_App.models import ClassicalResource, PrincipalInvestigator, RunDeputy
from YSE_App.tests.fixtures_minimal import audit_fields, create_instrument_stack, create_test_user


class RunPermissionsTests(TestCase):
    def setUp(self):
        self.owner = create_test_user("syntheticowner", is_staff=False)
        self.deputy = create_test_user("syntheticdeputy", is_staff=False)
        self.group = Group.objects.create(name="Synthetic team")
        self.owner.groups.add(self.group)
        self.deputy.groups.add(self.group)
        audit = audit_fields(self.owner)
        pi = PrincipalInvestigator.objects.create(name="Synthetic PI", user=self.owner, **audit)
        instrument = create_instrument_stack(self.owner)[1]
        self.runs = [ClassicalResource.objects.create(
            telescope=instrument.telescope, principal_investigator=pi, begin_date_valid=timezone.now(),
            end_date_valid=timezone.now(), **audit) for _ in range(3)]
        self.url = reverse("run_permissions")
        self.client.force_login(self.owner)
        self.data = {"action": "add", "group": self.group.pk, "run": [r.pk for r in self.runs[:2]]}

    def test_preview_and_apply(self):
        self.assertContains(self.client.get(self.url), "Select all results")
        response = self.client.post(self.url, self.data)
        self.assertFalse(self.runs[0].groups.exists())
        self.data["confirm"] = response.context["token"]
        self.assertTrue(self.data["confirm"])
        self.assertEqual(self.client.post(self.url, self.data).status_code, 302)
        self.assertEqual([r.groups.exists() for r in self.runs], [True, True, False])
        self.assertContains(self.client.post(self.url, dict(self.data, action="remove", confirm="")), "final group")

    def test_membership_is_required_even_for_pi(self):
        other = Group.objects.create(name="Other synthetic group")
        response = self.client.post(self.url, dict(self.data, group=other.pk))
        self.assertIn("group", response.context["form"].errors)
        self.runs[0].groups.add(other)
        self.assertEqual(self.client.post(self.url, self.data).status_code, 403)
        self.assertFalse(self.runs[1].groups.exists())

    def test_mixed_selection_and_revocation(self):
        self.client.force_login(self.deputy)
        RunDeputy.objects.create(resource=self.runs[0], user=self.deputy)
        self.assertEqual(self.client.post(self.url, self.data).status_code, 403)
        self.data["run"] = [self.runs[0].pk]
        self.data["confirm"] = self.client.post(self.url, self.data).context["token"]
        RunDeputy.objects.all().delete()
        self.assertEqual(self.client.post(self.url, self.data).status_code, 403)
        self.assertFalse(self.runs[0].groups.exists())

    def test_appointment_and_transfer(self):
        def apply(action, **kwargs):
            data = dict(kwargs, action=action, run=[self.runs[0].pk])
            data["confirm"] = self.client.post(self.url, data).context["token"]
            self.assertEqual(self.client.post(self.url, data).status_code, 302)
        apply("appoint", deputy=self.deputy.username)
        self.assertTrue(self.runs[0].run_deputies.exists())
        other = PrincipalInvestigator.objects.create(name="Synthetic second", user=self.deputy, **audit_fields(self.owner))
        apply("transfer", pi=other.pk)
        self.runs[0].refresh_from_db()
        self.assertEqual(self.runs[0].principal_investigator, other)
        self.assertFalse(self.runs[0].run_deputies.exists())
