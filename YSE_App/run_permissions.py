"""Preview and atomically edit classical run permissions (#1090)."""
import json
from auditlog.models import LogEntry
from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import Group, User
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q, F
from django.shortcuts import redirect, render
from django.views.decorators.http import require_http_methods

from YSE_App.common.collaboration_groups import PUBLIC_COLLABORATION_GROUP_NAME
from YSE_App.models import ClassicalResource, PrincipalInvestigator, RunDeputy, AllocationDelegate

SALT = "yse.run-permissions"


class Changes(forms.Form):
    action = forms.ChoiceField(choices=[
        ("add", "Add group"), ("remove", "Remove group"), ("transfer", "Transfer PI"),
        ("appoint", "Add run deputy"), ("dismiss", "Remove run deputy"),
    ])
    group = forms.ModelChoiceField(Group.objects.exclude(name=PUBLIC_COLLABORATION_GROUP_NAME).order_by("name"), required=False)
    pi = forms.ModelChoiceField(PrincipalInvestigator.objects.filter(user__is_active=True).order_by("name"),
                                required=False, label="New PI")
    deputy = forms.CharField(required=False, label="Deputy username", max_length=150)

    def __init__(self, user, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["group"].queryset = self.fields["group"].queryset.filter(user=user)
        if not managed(user).exists():
            self.fields["pi"].queryset = PrincipalInvestigator.objects.none()

    def clean(self):
        data = super().clean()
        action = data.get("action")
        if action in ("add", "remove") and not data.get("group"):
            raise ValidationError("Choose a group.")
        if action == "transfer" and not data.get("pi"):
            raise ValidationError("Choose a PI with an active account.")
        if action in ("appoint", "dismiss"):
            deputy = User.objects.filter(username=data.get("deputy")).first()
            if not deputy or (action == "appoint" and not deputy.is_active):
                raise ValidationError("Choose a valid deputy.")
            data["deputy"] = deputy
        return data


def managed(user):
    # Honor program deputies only when the program PI also leads this run.
    return (ClassicalResource.objects.filter(
        Q(principal_investigator__user=user) | Q(run_deputies__user=user) |
        Q(allocation__delegates__user=user, allocation__principal_investigator=F("principal_investigator")))
        .distinct().select_related("telescope", "principal_investigator", "allocation")
        .prefetch_related("groups", "run_deputies__user", "allocation__delegates__user")
        .order_by("-begin_date_valid", "pk"))


def state(run):
    return [run.principal_investigator_id, sorted(g.pk for g in run.groups.all()),
            sorted(d.user_id for d in run.run_deputies.all())]


def plan(run, user, action, target, memberships):
    before = state(run)
    pi, groups, deputies = before
    if action in ("add", "remove"):
        if target.pk not in memberships or (groups and memberships.isdisjoint(groups)):
            raise PermissionDenied
        updated = set(groups)
        if action == "add":
            updated.add(target.pk)
        else:
            updated.discard(target.pk)
            if not updated and groups:
                raise ValidationError("Removing the final group would open this run to everyone.")
        groups = sorted(updated)
    else:
        if run.principal_investigator.user_id != user.pk:
            raise PermissionDenied
        if action == "transfer":
            if pi != target.pk:
                pi, deputies = target.pk, []
        elif action == "appoint":
            if target == user:
                raise ValidationError("The PI already manages this run.")
            deputies = sorted(set(deputies) | {target.pk})
        else:
            deputies = sorted(set(deputies) - {target.pk})
    return [run.pk, before, [pi, groups, deputies]]


@transaction.atomic
def review(user, ids, action, target, token):
    if not ids:
        raise ValidationError("Select at least one run.")
    if token:
        list(ClassicalResource.objects.select_for_update().filter(pk__in=ids).order_by("pk"))
        list(RunDeputy.objects.select_for_update().filter(resource_id__in=ids))
        list(AllocationDelegate.objects.select_for_update().filter(
            allocation__classicalresource_resources__pk__in=ids, user=user))
    runs = list(managed(user).filter(pk__in=ids).order_by("pk"))
    if len(runs) != len(ids):
        raise PermissionDenied
    memberships = set(user.groups.values_list("pk", flat=True))
    changes = [plan(run, user, action, target, memberships) for run in runs]
    payload = [user.pk, action, target.pk, changes]
    if not token:
        return signing.dumps(payload, salt=SALT, compress=True), runs
    try:
        if signing.loads(token, salt=SALT, max_age=600) != payload:
            raise signing.BadSignature()
    except signing.BadSignature:
        raise ValidationError("Selection or permissions changed. Preview again.")
    changed = 0
    for run, (_, before, after) in zip(runs, changes):
        if before == after:
            continue
        run.principal_investigator_id = after[0]
        run.modified_by = user
        run.save(update_fields=["principal_investigator", "modified_by", "modified_date"])
        if before[1] != after[1]:
            run.groups.set(after[1])
        if before[2] != after[2]:
            run.run_deputies.exclude(user_id__in=after[2]).delete()
            for pk in set(after[2]) - set(before[2]):
                RunDeputy.objects.create(resource=run, user_id=pk)
        LogEntry.objects.log_create(run, actor=user, action=LogEntry.Action.UPDATE,
                                    changes=json.dumps({"run_permissions": [before, after]}))
        changed += 1
    return changed


@login_required
@require_http_methods(["GET", "POST"])
def permissions(request):
    term = request.GET.get("q", "").strip()
    form = Changes(request.user, request.POST if request.method == "POST" else None)
    token, selection, target = "", [], None
    if form.is_valid():
        data = form.cleaned_data
        action = data["action"]
        key = {"add": "group", "remove": "group", "transfer": "pi"}.get(action, "deputy")
        target = data[key]
        try:
            ids = sorted(set(int(i) for i in request.POST.getlist("run")))
            confirm = request.POST.get("confirm")
            result = review(request.user, ids, action, target, confirm)
            if confirm:
                messages.success(request, "Updated %d of %d runs." % (result, len(ids)))
                return redirect("run_permissions")
            token, selection = result
        except (ValueError, OverflowError):
            form.add_error(None, "Invalid run selection.")
        except ValidationError as exc:
            form.add_error(None, exc)
    runs = managed(request.user)
    if term:
        runs = runs.filter(Q(telescope__name__icontains=term) | Q(principal_investigator__name__icontains=term))
    return render(request, "YSE_App/run_permissions.html", {
        "runs": selection or runs, "form": form, "term": term, "token": token, "target": target,
        "action_label": dict(form.fields["action"].choices).get(request.POST.get("action")),
    })
