from django.db import models
from django.forms import ModelForm
from django import forms
from django.contrib.auth.models import Group
from YSE_App.models import *
from django.utils import timezone
from datetime import timedelta
from YSE_App.queries.yse_python_queries import python_query_reg

class TransientForm(ModelForm):
    class Meta:
        model = Transient
        fields = [
            'status',
            'obs_group',
            'non_detect_band',
            'best_spec_class',
            'best_spectrum',
            'host',
            'abs_mag_peak_band',
            'host',
            'name',
            'ra',
            'dec',
            'disc_date',
            'candidate_hosts',
            'redshift',
            'redshift_err',
            'redshift_source',
            'non_detect_date',
            'non_detect_limit',
            'mw_ebv',
            'abs_mag_peak',
            'abs_mag_peak_date',
            'postage_stamp_file']

class TransientFollowupForm(ModelForm):
    audience_groups = forms.ModelMultipleChoiceField(
        queryset=Group.objects.none(),
        required=False,
        label="Collaboration groups",
        widget=forms.CheckboxSelectMultiple,
    )

    status = forms.ModelChoiceField(
        FollowupStatus.objects.all(),
        initial=FollowupStatus.objects.filter(name='Requested').first())
    # Use empty querysets at class definition time. Evaluating ClassicalResource
    # here (e.g. ``if len(qs)``) runs during ``migrate`` URL checks before
    # migrations like ``creator_only`` are applied and breaks CI/deploy.
    classical_resource = forms.ModelChoiceField(
        queryset=ClassicalResource.objects.none(),
        required=False)
    valid_start = forms.DateTimeField(required=False)
    valid_stop = forms.DateTimeField(required=False)
    comment = forms.CharField(
        required=False,
        widget=forms.TextInput(attrs={'autocomplete': 'off'}),
    )
    # Optional: the view falls back to DEFAULT_PRIORITY (4.0) when omitted so
    # legacy clients/tests that do not post a priority still succeed.
    priority = forms.FloatField(
        required=False,
        initial=4.0,
        min_value=1.0,
        max_value=5.0,
        widget=forms.NumberInput(attrs={'step': '0.1', 'min': '1.0', 'max': '5.0'}),
    )

    def __init__(self, *args, user=None, transient_id=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._user = user
        self.fields["valid_start"].required = False
        self.fields["valid_stop"].required = False
        if transient_id is not None:
            self.fields["transient"].initial = transient_id
            self.fields["transient"].widget = forms.HiddenInput()
        self.show_audience_picker = False
        self.followup_audience_choices = []
        self.followup_audience_shown = []
        self.followup_audience_more = []
        self.resource_audience_map = {}

        valid_after = timezone.now() - timedelta(days=1)
        # Classical nights: chronological, soonest first (that first entry is
        # the default), and a night drops out the morning after the run in
        # the observatory's time zone. See services/classical_nights.py.
        from YSE_App.services.classical_nights import upcoming_classical_resources

        if user is not None:
            from YSE_App import view_utils

            self.fields["classical_resource"].queryset = upcoming_classical_resources(
                view_utils.get_authorized_classical_resources(user)
            )
            self.fields["too_resource"].queryset = (
                view_utils.get_authorized_too_resources(user)
                .filter(end_date_valid__gt=valid_after)
                .order_by("telescope__name")
            )
            self.fields["queued_resource"].queryset = (
                view_utils.get_authorized_queued_resources(user)
                .filter(end_date_valid__gt=valid_after)
                .order_by("telescope__name")
            )
        else:
            # Non-user forms (admin/tests): same night rule, every resource.
            self.fields["classical_resource"].queryset = upcoming_classical_resources(
                ClassicalResource.objects.all()
            )

        classical_qs = self.fields["classical_resource"].queryset
        if classical_qs.exists():
            initial_resource = classical_qs.first()
            self.fields["classical_resource"].initial = initial_resource
            self.fields["valid_start"].initial = initial_resource.begin_date_valid
            self.fields["valid_stop"].initial = initial_resource.end_date_valid

        if user is not None:
            self.fields["audience_groups"].queryset = user.groups.order_by("name")
            self.show_audience_picker = user.groups.exists()
            from YSE_App.services.audience import (
                build_followup_audience_choices,
                build_followup_resource_audience_map,
            )

            linked_resource = self._linked_resource_from_bound_data()
            self.followup_audience_choices = build_followup_audience_choices(
                user, linked_resource
            )
            eligible_ids = [
                choice["group"].pk
                for choice in self.followup_audience_choices
                if choice["checked"]
            ]
            self.followup_audience_shown = [
                c for c in self.followup_audience_choices if not c["hidden"]
            ]
            self.followup_audience_more = [
                c for c in self.followup_audience_choices if c["hidden"]
            ]
            self.followup_audience_more_eligible = any(c["enabled"] for c in self.followup_audience_more)
            self.fields["audience_groups"].initial = eligible_ids
            self.resource_audience_map = build_followup_resource_audience_map(self)
            self.public_group_id = next(
                (
                    choice["group"].pk
                    for choice in self.followup_audience_choices
                    if choice["is_public_group"]
                ),
                None,
            )

    def _linked_resource_from_bound_data(self):
        data = self.data if self.is_bound else None
        for field_name in ("classical_resource", "too_resource", "queued_resource"):
            if data is not None:
                raw_pk = data.get(field_name)
                if raw_pk:
                    return self.fields[field_name].queryset.filter(pk=raw_pk).first()
            initial = self.fields[field_name].initial
            if initial is not None:
                if hasattr(initial, "pk"):
                    return initial
                return self.fields[field_name].queryset.filter(pk=initial).first()
        return None

    def clean(self):
        cleaned_data = super().clean()
        classical = cleaned_data.get("classical_resource")
        too = cleaned_data.get("too_resource")
        queued = cleaned_data.get("queued_resource")
        linked_resource = classical or too or queued
        if classical:
            cleaned_data["valid_start"] = classical.begin_date_valid
            cleaned_data["valid_stop"] = classical.end_date_valid
        elif not cleaned_data.get("valid_start") or not cleaned_data.get("valid_stop"):
            if too or queued:
                raise forms.ValidationError(
                    "Provide a date range for ToO or queued follow-up requests."
                )
            raise forms.ValidationError(
                "Select a classical, ToO, or queued resource for this follow-up."
            )

        if self._user is not None:
            from rest_framework.exceptions import ValidationError as DRFValidationError
            from YSE_App.services.audience import (
                resolve_followup_audience,
                resource_is_creator_only,
            )

            if not linked_resource:
                raise forms.ValidationError(
                    "Select a classical, ToO, or queued resource for this follow-up."
                )

            selected = cleaned_data.get("audience_groups")
            selected_list = list(selected) if selected is not None else []
            if not selected_list and not resource_is_creator_only(linked_resource):
                raise forms.ValidationError(
                    {
                        "audience_groups": "Select at least one collaboration group.",
                    }
                )

            try:
                resolve_followup_audience(
                    self._user,
                    cleaned_data.get("transient").pk
                    if cleaned_data.get("transient") is not None
                    else 0,
                    audience_groups=selected_list,
                    linked_resource=linked_resource,
                    explicit_audience=True,
                )
            except DRFValidationError as exc:
                raise forms.ValidationError(exc.detail) from exc
        return cleaned_data

    class Meta:
        model = TransientFollowup
        fields = [
            'status',
            'too_resource',
            'classical_resource',
            'queued_resource',
            'comment',
            'valid_start',
            'valid_stop',
            'priority',
            'offset_star_ra',
            'offset_star_dec',
            'offset_north',
            'offset_east',
            'transient']

class ClassicalResourceForm(ModelForm):

    observing_date = forms.DateTimeField()

    class Meta:
        model = ClassicalResource
        fields = [
            'telescope',
            'principal_investigator',
            'creator_only',
        ]

class ToOResourceForm(ModelForm):

    awarded_too_hours = forms.FloatField(initial=0)
    used_too_hours = forms.FloatField(initial=0)
    awarded_too_triggers = forms.FloatField(initial=0)
    used_too_triggers = forms.FloatField(initial=0)

    class Meta:
        model = ToOResource
        fields = [
            'telescope',
            'principal_investigator',
            'begin_date_valid',
            'end_date_valid',
            'awarded_too_hours',
            'used_too_hours',
            'awarded_too_triggers',
            'used_too_triggers',
            'creator_only',
        ]

class SurveyFieldForm(ModelForm):

    valid_start = forms.DateTimeField()
    valid_stop = forms.DateTimeField()
    coord = forms.CharField()
    # The queryset is evaluated per request (not at import time), so a GPC
    # instrument added after the process started is offered, and a fresh
    # database does not silently fall back to the auto-generated model field.
    instrument = forms.ModelChoiceField(
        queryset=Instrument.objects.filter(name__startswith='GPC').order_by('name'),
        required=True)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        first = self.fields['instrument'].queryset.first()
        if first is not None:
            self.fields['instrument'].initial = first

    class Meta:
        model = SurveyField
        fields = ['field_id',
                  'cadence',
                  'ztf_field_id',
                  'instrument']

class SurveyObsForm(ModelForm):

    survey_obs_date = forms.DateTimeField()

    # Choices are filled in per request by __init__ (see ztf_field_choices);
    # the view reads cleaned_data['ztf_field_id'] as a list of strings.
    ztf_field_id = forms.MultipleChoiceField(
        choices=[],
        required=True)

    instrument = forms.MultipleChoiceField(
        choices=[['GPC1','GPC1'],['GPC2','GPC2']],
        initial=['GPC1','GPC1'],
        required=True)

    @staticmethod
    def ztf_field_choices():
        """Distinct non-ZTF survey field ids, ordered, as (value, label) pairs."""
        ids = (SurveyField.objects.filter(~Q(obs_group__name='ZTF'))
               .exclude(ztf_field_id__isnull=True)
               .exclude(ztf_field_id='')
               .values_list('ztf_field_id', flat=True)
               .distinct().order_by('ztf_field_id'))
        return [(i, i) for i in ids]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        choices = self.ztf_field_choices()
        self.fields['ztf_field_id'].choices = choices
        if choices:
            self.fields['ztf_field_id'].initial = [choices[0][0]]

    class Meta:
        model = SurveyObservation
        fields = ['survey_obs_date','ztf_field_id','priority','instrument']


class OncallForm(ModelForm):

    valid_start = forms.DateTimeField()
    valid_stop = forms.DateTimeField()
    # Evaluated per request: users added to the YSE group after start-up are
    # offered, and on a fresh database the field still exists (the POST handler
    # reads cleaned_data['user'], which used to raise KeyError there).
    user = forms.ModelChoiceField(
        queryset=(User.objects.filter(groups__name='YSE')
                  .filter(~Q(username='admin'))
                  .order_by('username')),
        required=True)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        first = self.fields['user'].queryset.first()
        if first is not None:
            self.fields['user'].initial = first

    class Meta:
        model = YSEOnCallDate
        fields = [] #['field_id',
        #		  'cadence',
        #		  'ztf_field_id',
        #		  'instrument']



class TransientCommentForm(ModelForm):
    is_public = forms.BooleanField(
        required=False,
        initial=False,
        label="Public",
    )
    audience_groups = forms.ModelMultipleChoiceField(
        queryset=Group.objects.none(),
        required=False,
        label="Collaboration groups",
        widget=forms.CheckboxSelectMultiple,
    )

    def __init__(self, *args, user=None, transient_id=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.show_audience_picker = False
        self.initial_is_public = False
        if user is not None and transient_id is not None:
            from YSE_App.services.audience import (
                comment_picker_initial,
                selectable_audience_groups,
            )
            from YSE_App.services.groups import comment_default_public

            # Offer the picker groups (no system, inactive or user-hidden groups, #440) but
            # keep validating against every selectable group (any of the user's groups).
            from YSE_App.services.groups import picker_groups

            selectable = selectable_audience_groups(user, transient_id)
            shown = picker_groups(user, selectable)
            self.fields["audience_groups"].queryset = selectable
            self.fields["audience_groups"].choices = [(g.pk, g.name) for g in shown]
            self.fields["audience_groups"].initial = comment_picker_initial(user, shown, transient_id)
            self.fields["is_public"].initial = comment_default_public(user)
            self.initial_is_public = self.fields["is_public"].initial
            self.show_audience_picker = bool(shown)

    class Meta:
        model = Log
        fields = [
            'comment',
            'transient']


class TransientObservationTaskForm(ModelForm):
    class Meta:
        model = TransientObservationTask
        fields = [
            'status',
            'instrument_config',
            'exposure_time',
            'number_of_exposures',
            'desired_obs_date',
            'actual_obs_date',
            'description',
            'followup']

class QueryModelChoiceField(forms.ModelChoiceField):
    def label_from_instance(self, obj):
        return str(obj)

class AddDashboardQueryForm(ModelForm):
    query = QueryModelChoiceField(Query.objects.all(),required=False)
    query_names = [('', '---------')] + [(q,q) for i,q in enumerate(python_query_reg.all.keys())]
    python_query = forms.ChoiceField(choices=query_names,required=False)

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        # Built-in lists: show readable names, keep the registry key as the value.
        self.fields['python_query'].choices = [('', '---------')] + [
            (key, str(key).replace('_', ' ')) for key in python_query_reg.all.keys()
        ]
        # Saved queries: "My queries" first, then everyone else's as "Shared" (#815).
        # The queryset (and so validation) is unchanged; only the presentation is grouped.
        if user is not None and getattr(user, 'pk', None) is not None:
            field = self.fields['query']
            queries = list(field.queryset.order_by('title'))
            mine = [(q.pk, field.label_from_instance(q)) for q in queries
                    if q.created_by_user_id == user.pk]
            shared = [(q.pk, field.label_from_instance(q)) for q in queries
                      if q.created_by_user_id != user.pk]
            groups = [('', field.empty_label)]
            if mine:
                groups.append(('My queries', mine))
            if shared:
                groups.append(('Shared', shared))
            field.choices = groups

    class Meta:
        model = UserQuery
        fields = [
            'query','python_query']

class RemoveDashboardQueryForm(ModelForm):
    #query = QueryModelChoiceField(Query.objects.all())

    class Meta:
        model = UserQuery
        fields = ['id']

class AddFollowupNoticeForm(ModelForm):
    telescope = QueryModelChoiceField(Telescope.objects.all())
    #import pdb; pdb.set_trace()
    class Meta:
        model = UserTelescopeToFollow
        fields = ['telescope']
    #		'id']

class RemoveFollowupNoticeForm(ModelForm):
    telescope = QueryModelChoiceField(Telescope.objects.all())

    class Meta:
        model = UserTelescopeToFollow
        fields = [
            'id']


class _GroupNamesField(forms.MultipleChoiceField):
    """Collaboration group names. The choices shown are those read when the server process started,
    so drawing the form costs no query; a submitted name missing from them is looked up, so a group
    created since (or a list drawn by another server process) is still valid (#898)."""

    def valid_value(self, value):
        return super().valid_value(value) or Group.objects.filter(name=value).exists()


class SpectrumUploadForm(ModelForm):
    filename = forms.FileField()
    # Browsers send datetime-local values with or without seconds (#898).
    obs_date = forms.DateTimeField(input_formats=['%Y-%m-%dT%H:%M', '%Y-%m-%dT%H:%M:%S', '%Y-%m-%dT%H:%M:%S.%f',
                                                  '%Y-%m-%d %H:%M', '%Y-%m-%d %H:%M:%S'])
    obs_group = forms.ModelChoiceField(
        ObservationGroup.objects.filter(Q(name='SSS') | Q(name='Foundation') |
                                        Q(name='TESS') | Q(name='YSE') |
                                        Q(name='UCSC') |
                                        Q(name='Other')))
    data_quality = forms.ModelChoiceField(
        DataQuality.objects.filter(Q(name='Quicklook')),required=False)

    qs = [(i['name'], i['name']) for i in Group.objects.all().values('name').distinct().order_by('name')]
    permissions = _GroupNamesField(choices=qs, required=False)
    # PIs of the spectrum (#446); names only are shown.
    pis = forms.ModelMultipleChoiceField(
        PrincipalInvestigator.objects.order_by('name'), required=False, label='PI(s)')

    # Optional reference (#646): an ADS bibcode (19 characters) or free text such as a TNS reference.
    reference = forms.CharField(max_length=512, required=False, label='Reference')

    spec_instruments = [
        'SED-Machine','P200-TSPEC','SPRAT',
        'LFC','DBSP','MIKE','LDSS-3',
        'aade - MagE','aade - Boller & Chivens',
        'WFC3','STIS','IRS','B&C-Asi-1.22m',
        'IMACS','lay - LDSS-2','ALFOSC',
        'Mod-spec','B&C-duPont',
        'WFCCD','V-grism','UV-grism',
        'X-Shooter','EFOSC-2.2','Sofi',
        'EFOSC2-NTT','EMMI','EFOSC2-3.6',
        'OSIRIS','FLOYDS-N','FLOYDS-S','NIRC2',
        'NIRSPEC','NIRES','KCWI','ESI',
        'DEIMOS','OSIRIS','MOSFIRE','LRIS','LRS2',
        'HIRES','GMOS','GMOS-N','GMOS-S','Goodman','KAST','WiFeS','WFCCD','DIS','Binospec','SpeX','UVES',
        'GNIRS','FLAMINGOS-2','DOLORES']
    instrument = forms.ModelChoiceField(Instrument.objects.filter(Q(name__in=spec_instruments)))

    class Meta:
        model = TransientSpectrum
        fields = ('transient','ra',
                  'dec','spec_phase')#,'obs_group','instrument')

class AutomatedSpectrumRequest(ModelForm):

    spec_instruments = ['FLOYDS-N','FLOYDS-S','Goodman']
    instrument = forms.ModelChoiceField(Instrument.objects.filter(Q(name__in=spec_instruments)))
    exp_time = forms.IntegerField(initial=1800) # 1800s seems like a reasonable default
    spectrum_valid_start = forms.DateTimeField()
    spectrum_valid_stop = forms.DateTimeField()

    class Meta:
        model = TransientFollowup
        fields =('transient',)
  
