"""Django Admin. Catalogue records are maintained here. Recovery state (deal
status, attempts, cases, events, consent timestamps) is read-only; retailer
actions call the guarded services so locks, audit events and suppression
rules always apply."""
import re
import uuid

from django import forms
from django.contrib import admin, messages
from django.contrib.admin.helpers import ActionForm
from django.core.exceptions import PermissionDenied
from django.db import transaction

from .models import (
    BusinessEvent, CompatibilityConfiguration, ConfigStatus, ConfigurationItem, Customer, Deal, DeliveryAddress,
    DeliveryZone, EscalationCase, Inventory, LineDiscount, Order, QualificationRun, OrderLine, Product, Quote, QuoteCandidate, QuoteLine, QuoteRequirements,
    RecoveryAttempt, RecoveryControl, Reservation,
)
from .services import deals as deal_svc, dispatch, escalation, release, verification


class ReadOnlyAdmin(admin.ModelAdmin):
    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Product)
class ProductAdmin(admin.ModelAdmin):
    list_display = ("sku", "name", "role", "is_optional", "active", "net_unit_price_paise", "tax_bps")
    list_filter = ("role", "active", "is_synthetic")
    search_fields = ("sku", "name")


class InventoryForm(forms.ModelForm):
    stock_reason = forms.CharField(max_length=200, required=False, label="Reason for the stock change",
                                   help_text="Required when changing on hand (stock count, receipt, loss).")
    # The on-hand value the staff member saw when the page rendered (release
    # closure, §5d): a stale form is refused under the row lock.
    expected_on_hand = forms.IntegerField(widget=forms.HiddenInput, required=False)

    class Meta:
        model = Inventory
        fields = ("product", "on_hand")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance is not None and self.instance.pk is not None:
            self.fields["expected_on_hand"].initial = self.instance.on_hand


@admin.register(Inventory)
class InventoryAdmin(admin.ModelAdmin):
    """Retailer stock records. ``reserved`` belongs to the reservation
    services and is never editable here; the product of a row is fixed; rows
    are never deleted. On-hand changes go through services.inventory (row
    lock, optimistic check, never below the reserved units, audited)."""

    form = InventoryForm
    list_display = ("product", "on_hand", "reserved", "available")

    @admin.display(description="Available")
    def available(self, obj):
        return obj.on_hand - obj.reserved

    def get_readonly_fields(self, request, obj=None):
        return ("product", "reserved") if obj is not None else ("reserved",)

    def has_delete_permission(self, request, obj=None):
        return False

    def save_model(self, request, obj, form, change):
        from .services import inventory

        if not change:
            obj.reserved = 0
            super().save_model(request, obj, form, change)
            return
        if "on_hand" not in form.changed_data:
            return
        stored = form.cleaned_data.get("expected_on_hand")
        if stored is None:
            messages.error(request, "Stock not changed: reload the page (the form did not carry the value it was "
                                    "based on).")
            return
        try:
            inventory.set_on_hand(obj.product.sku, obj.on_hand, actor=request.user.get_username(),
                                  reason=form.cleaned_data.get("stock_reason") or "", expected_on_hand=stored)
        except inventory.InventoryRefused as exc:
            messages.error(request, "Stock not changed: %s" % exc)


class ConfigurationItemInline(admin.TabularInline):
    model = ConfigurationItem
    extra = 0


VERIFICATION_FIELDS = ("status", "evidence_reference", "evidence_revision", "verified_by", "verified_at", "coverage",
                       "verified_component_key", "verified_component_fingerprint")


@admin.register(CompatibilityConfiguration)
class CompatibilityConfigurationAdmin(admin.ModelAdmin):
    """The generic change form never writes verification columns (M1-G5):
    a stale form cannot restore or overwrite evidence. Verification and
    revocation go through recovery.services.verification."""

    list_display = ("label", "status", "family", "evidence_reference", "evidence_revision")
    list_filter = ("status",)
    inlines = [ConfigurationItemInline]
    actions = ["revoke_selected_configurations"]

    def get_readonly_fields(self, request, obj=None):
        if obj is None:  # add: status may be chosen, but only unverified/unsupported
            return tuple(f for f in VERIFICATION_FIELDS if f != "status")
        return VERIFICATION_FIELDS

    def formfield_for_choice_field(self, db_field, request, **kwargs):
        if db_field.name == "status":
            kwargs["choices"] = [(v, label) for v, label in ConfigStatus.choices if v != ConfigStatus.VERIFIED]
        return super().formfield_for_choice_field(db_field, request, **kwargs)

    def save_model(self, request, obj, form, change):
        if not change and obj.status == ConfigStatus.VERIFIED:
            raise PermissionDenied("configurations cannot be created as verified")
        super().save_model(request, obj, form, change)

    @admin.action(description="Revoke verification (keeps the evidence and its revision)",
                  permissions=["change"])
    def revoke_selected_configurations(self, request, queryset):
        revoked = 0
        for cfg in queryset.filter(status=ConfigStatus.VERIFIED):
            try:
                verification.revoke_configuration(cfg.pk, expected_revision=cfg.evidence_revision,
                                                  actor=request.user.get_username(), reason="admin action")
                revoked += 1
            except verification.VerificationConflict as exc:
                messages.error(request, str(exc))
        messages.success(request, "Revoked %d configuration(s)." % revoked)

    def has_delete_permission(self, request, obj=None):
        # A verified configuration must be revoked before deletion (also a DB trigger).
        if obj is not None and obj.status == "verified":
            return False
        return super().has_delete_permission(request, obj)

    def delete_queryset(self, request, queryset):
        super().delete_queryset(request, queryset.exclude(status="verified"))


@admin.register(DeliveryZone)
class DeliveryZoneAdmin(admin.ModelAdmin):
    list_display = ("pin_code", "enabled", "net_fee_paise", "retailer_backed")


STAFF_DECISION_ID = re.compile(r"[0-9a-f]{32}")


def _new_decision_id():
    return uuid.uuid4().hex


class StaffDecisionActionForm(ActionForm):
    """Every rendering of the customer list carries a new withdrawal decision
    identity; resubmitting the same page repeats the same decision."""

    decision_id = forms.CharField(required=False, label="", widget=forms.HiddenInput, initial=_new_decision_id)


@admin.register(Customer)
class CustomerAdmin(admin.ModelAdmin):
    list_display = ("masked_phone", "display_name", "opted_in_at", "opted_out_at", "is_synthetic")
    readonly_fields = ("phone_e164", "opted_in_at", "opt_in_evidence", "opted_out_at", "created_at", "is_synthetic")
    fields = ("display_name",) + readonly_fields
    actions = ["record_staff_opt_out"]
    action_form = StaffDecisionActionForm

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def save_model(self, request, obj, form, change):
        # Only the editable field is written, under the customer lock, so a
        # STOP or renewal committed after the form loaded is never
        # overwritten by the stale instance.
        if not change or set(form.changed_data) - {"display_name"}:
            raise PermissionDenied("only display_name can be edited here")
        with transaction.atomic():
            Customer.objects.select_for_update().filter(pk=obj.pk).values_list("pk", flat=True).get()
            Customer.objects.filter(pk=obj.pk).update(display_name=obj.display_name)

    @admin.action(description="Record opt-out (customer asked the retailer)", permissions=["change"])
    def record_staff_opt_out(self, request, queryset):
        # One staff decision per page rendering (decision_id); the identity
        # per customer is checked under that customer's lock by the service.
        decision_id = request.POST.get("decision_id", "")
        if not STAFF_DECISION_ID.fullmatch(decision_id):
            messages.error(request, "Opt-out not recorded: the request carried no valid decision identity. "
                                    "Reload the customer list and repeat the action.")
            return None
        staff = request.user.get_username()
        applied, refused = 0, 0
        for customer in queryset.order_by("pk"):
            try:
                dispatch.record_opt_out(customer.pk, source="staff", actor=staff,
                                        decision_key="STAFF-%s-%d" % (decision_id, customer.pk),
                                        evidence_ref="staff withdrawal decision %s" % decision_id)
                applied += 1
            except dispatch.WithdrawalRefused:
                refused += 1
        if applied:
            messages.success(request, "Opt-out recorded for %d customer(s); a repeated submission of the same "
                                      "decision changes nothing." % applied)
        if refused:
            messages.error(request, "Opt-out refused for %d customer(s): this decision identity was already used "
                                    "for a different decision. Reload the customer list." % refused)


class QuoteLineInline(admin.TabularInline):
    model = QuoteLine
    fields = ("sku_snapshot", "name_snapshot", "quantity", "line_net_paise", "line_tax_paise")
    readonly_fields = fields
    can_delete = False
    extra = 0

    def has_add_permission(self, request, obj=None):
        return False


class IssueOriginalQuotationForm(forms.ModelForm):
    """Authoritative original quotation issuance form for DealAdmin add view.
    Delegates pricing, line snapshots, expiry and audit logging strictly to
    recovery.services.deals.create_deal_with_original_quote."""

    configuration = forms.ModelChoiceField(
        queryset=CompatibilityConfiguration.objects.filter(status=ConfigStatus.VERIFIED).order_by("label"),
        required=False,
        label="Verified core configuration (optional)",
        help_text="Preload all core hardware components from a retailer-verified build.",
    )
    extra_products = forms.ModelMultipleChoiceField(
        queryset=Product.objects.filter(active=True).order_by("is_synthetic", "role", "sku"),
        required=False,
        label="Additional / custom components (e.g. monitor or individual SKUs)",
        help_text="Select optional accessories (such as a monitor) or build a custom component list.",
    )

    class Meta:
        model = Deal
        fields = ("customer", "reference", "is_synthetic")

    def clean(self):
        cleaned = super().clean()
        cfg = cleaned.get("configuration")
        extras = list(cleaned.get("extra_products") or [])
        by_sku = {}
        if cfg is not None:
            resolved, unresolved = cfg.component_items()
            if unresolved:
                raise forms.ValidationError("Selected configuration has unresolved components.")
            for prod, qty in resolved:
                if not prod.active:
                    raise forms.ValidationError(f"Component {prod.sku} in selected configuration is inactive.")
                by_sku[prod.sku] = (prod, qty)
        for prod in extras:
            if prod.sku not in by_sku:
                by_sku[prod.sku] = (prod, 1)
        if not by_sku:
            raise forms.ValidationError("Select a verified configuration and/or at least one catalogue product.")
        cleaned["_resolved_lines"] = [by_sku[sku] for sku in sorted(by_sku)]
        return cleaned


@admin.register(Deal)
class DealAdmin(admin.ModelAdmin):
    list_display = ("reference", "customer", "status", "last_activity_at", "recovery_started_at", "is_synthetic")
    list_filter = ("status", "is_synthetic")
    readonly_fields = ("reference", "customer", "status", "last_activity_at", "recovery_started_at", "closed_at",
                       "is_synthetic", "created_at")
    actions = ["record_retailer_contact"]

    def has_add_permission(self, request):
        return request.user.has_perm("recovery.add_deal")

    def has_delete_permission(self, request, obj=None):
        return False

    def get_form(self, request, obj=None, change=False, **kwargs):
        if obj is None:
            kwargs["form"] = IssueOriginalQuotationForm
            kwargs["fields"] = ("customer", "reference", "configuration", "extra_products", "is_synthetic")
        return super().get_form(request, obj=obj, change=change, **kwargs)

    def get_readonly_fields(self, request, obj=None):
        if obj is None:
            return ()
        return self.readonly_fields

    def save_model(self, request, obj, form, change):
        if change:
            # Change view remains strictly read-only for deal state.
            return
        created = deal_svc.create_deal_with_original_quote(
            form.cleaned_data["customer"],
            form.cleaned_data["reference"],
            form.cleaned_data["_resolved_lines"],
            is_synthetic=form.cleaned_data["is_synthetic"],
        )
        obj.pk = created.pk

    @admin.action(description="Record retailer contact (resets idle clock)", permissions=["change"])
    def record_retailer_contact(self, request, queryset):
        for deal in queryset:
            dispatch.record_activity(deal.pk, source="retailer_contact")


@admin.register(Quote)
class QuoteAdmin(ReadOnlyAdmin):
    list_display = ("reference", "deal", "kind", "status", "fulfilment", "issued_at", "expires_at",
                    "total_payable_paise", "presented_at")
    list_filter = ("kind", "status")
    inlines = [QuoteLineInline]


class VerifiedRequirementsForm(forms.ModelForm):
    source_event_ref = forms.CharField(max_length=48, help_text="Reference of the customer's message")

    class Meta:
        model = QuoteRequirements
        fields = ("deal", "data")


@admin.register(QuoteRequirements)
class QuoteRequirementsAdmin(ReadOnlyAdmin):
    """Read-only, except that staff with ``add_quoterequirements`` record what
    the customer asked for. The entry is a proposal: it is presented to the
    customer as a brief and authorizes nothing until the customer confirms
    it exactly."""

    list_display = ("deal", "revision", "source", "authorized_by", "source_event", "created_at")
    form = VerifiedRequirementsForm

    def has_add_permission(self, request, obj=None):
        return request.user.has_perm("recovery.add_quoterequirements")

    def save_model(self, request, obj, form, change):
        from .services import quoting

        try:
            # Persists the proposal inside Admin's transaction; presentation is
            # deferred via transaction.on_commit strictly after outermost commit.
            rec = quoting.record_verified_requirements(obj.deal_id, requirements=form.cleaned_data["data"],
                                                        source_event_ref=form.cleaned_data["source_event_ref"],
                                                        authorized_by=request.user.get_username())
        except quoting.RequirementsInvalid as exc:
            raise PermissionDenied("requirements not recorded: %s" % exc)
        obj.pk = rec.pk


@admin.register(QuoteCandidate)
class QuoteCandidateAdmin(ReadOnlyAdmin):
    list_display = ("reference", "deal", "rank", "canonical_key", "fulfilment", "total_payable_paise")


class OrderLineInline(admin.TabularInline):
    model = OrderLine
    fields = ("sku_snapshot", "name_snapshot", "quantity", "line_net_paise", "line_tax_paise")
    readonly_fields = fields
    can_delete = False
    extra = 0

    def has_add_permission(self, request, obj=None):
        return False


class ReleaseActionForm(ActionForm):
    release_reason = forms.CharField(required=False, max_length=200, label="Release reason")


@admin.register(Order)
class OrderAdmin(ReadOnlyAdmin):
    """Orders are read-only; the only change is the staff release of an
    unpaid reservation, through services.release (idempotent, atomic)."""

    list_display = ("reference", "deal", "status", "payment_status", "total_payable_paise", "confirmed_at",
                    "review_due_at", "review_overdue_flag")
    list_filter = ("status", "payment_status")
    inlines = [OrderLineInline]
    actions = ["release_selected_reservations"]
    action_form = ReleaseActionForm

    @admin.display(boolean=True, description="Review overdue")
    def review_overdue_flag(self, obj):
        from django.utils import timezone

        return obj.review_overdue(timezone.now())

    def has_change_permission(self, request, obj=None):
        # Needed for the action only; the change form has no editable fields.
        return obj is None and request.user.has_perm("recovery.change_order")

    @admin.action(description="Release the stock reservation (unpaid order; the order is kept)",
                  permissions=["change"])
    def release_selected_reservations(self, request, queryset):
        reason = (request.POST.get("release_reason") or "").strip()
        if not reason:
            messages.error(request, "Release not performed: enter a release reason.")
            return
        done = repeated = 0
        for order_id in sorted(queryset.values_list("pk", flat=True)):  # sorted ids: consistent lock order
            try:
                _order, released = release.release_reservation(order_id, actor=request.user.get_username(),
                                                               reason=reason)
            except release.ReleaseRefused as exc:
                messages.error(request, str(exc))
                continue
            done, repeated = done + released, repeated + (not released)
        messages.success(request, "Reservations released: %d (already released: %d)." % (done, repeated))


class StaffServiceAdmin(admin.ModelAdmin):
    """Records created only through a guarded service (add form -> service)."""

    def has_change_permission(self, request, obj=None):
        return obj is None and super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        return False


class LineDiscountForm(forms.ModelForm):
    class Meta:
        model = LineDiscount
        fields = ("source_quote", "product", "amount_net_paise", "reason")


@admin.register(LineDiscount)
class LineDiscountAdmin(StaffServiceAdmin):
    """Approving a discount names the exact source quotation version, line
    and amount, and issues the one replacement version it authorizes."""

    form = LineDiscountForm
    list_display = ("deal", "source_quote", "product", "amount_net_paise", "replacement_total_paise", "status",
                    "approved_by", "approved_at")
    actions = ["revoke_selected"]

    def save_model(self, request, obj, form, change):
        from .services import discounts

        try:
            created, replacement = discounts.approve(source_quote_id=obj.source_quote_id, sku=obj.product.sku,
                                                     amount_net_paise=obj.amount_net_paise,
                                                     approved_by=request.user.get_username(), reason=obj.reason)
        except discounts.DiscountRefused as exc:
            raise PermissionDenied("discount not approved: %s" % exc)
        obj.pk = created.pk
        obj.deal_id = created.deal_id
        request._approved_discount_quote_id = replacement.pk

    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        response = super().changeform_view(request, object_id=object_id, form_url=form_url,
                                           extra_context=extra_context)
        quote_id = getattr(request, "_approved_discount_quote_id", None)
        if quote_id is not None:
            # Guarded presentation runs strictly after the staff approval transaction commits.
            from .services import presentation
            from .services.errors import ApiRefused

            try:
                code, quote = presentation.present_replacement(quote_id)
            except ApiRefused as exc:
                messages.warning(request, "Discount approved, but replacement offer could not be presented (%s)."
                                 % exc.code)
            else:
                if code == "OK":
                    messages.success(request, "Replacement offer %s presented to the customer." % quote.reference)
                else:
                    messages.warning(request, "Replacement offer %s prepared; presentation is %s."
                                     % (quote.reference, quote.presentation_state or "pending"))
        return response

    @admin.action(description="Revoke the discount approval", permissions=["change"])
    def revoke_selected(self, request, queryset):
        from .services import discounts

        for discount_id in sorted(queryset.values_list("pk", flat=True)):
            discounts.revoke(discount_id, actor=request.user.get_username())


@admin.register(DeliveryAddress)
class DeliveryAddressAdmin(StaffServiceAdmin):
    list_display = ("customer", "pin_code", "active", "verified_by", "verified_at")
    fields = ("customer", "address_text", "pin_code", "evidence_ref")

    def save_model(self, request, obj, form, change):
        from .services import delivery

        try:
            created = delivery.verify_address(obj.customer_id, address_text=obj.address_text, pin_code=obj.pin_code,
                                              verified_by=request.user.get_username(), evidence_ref=obj.evidence_ref)
        except delivery.AddressRefused as exc:
            raise PermissionDenied("address not recorded: %s" % exc)
        obj.pk = created.pk


@admin.register(QualificationRun)
class QualificationRunAdmin(StaffServiceAdmin):
    list_display = ("pk", "deal", "status", "environment", "operator", "started_at", "expires_at", "closed_at")
    fields = ("deal", "revision", "provider_account", "sender", "conversation_ref", "prerequisite_evidence",
              "expires_at")
    actions = ["close_selected"]

    def has_add_permission(self, request):
        return request.user.has_perm("recovery.operate_qualification")

    def has_change_permission(self, request, obj=None):
        return obj is None and request.user.has_perm("recovery.operate_qualification")

    def save_model(self, request, obj, form, change):
        from .services import qualification

        try:
            run = qualification.open_run(deal_id=obj.deal_id, operator=request.user.get_username(),
                                         revision=obj.revision, provider_account=obj.provider_account,
                                         sender=obj.sender, conversation_ref=obj.conversation_ref,
                                         prerequisite_evidence=obj.prerequisite_evidence, expires_at=obj.expires_at)
        except qualification.QualificationRefused as exc:
            raise PermissionDenied("run not opened: %s" % exc)
        obj.pk = run.pk

    @admin.action(description="Close the qualification run", permissions=["change"])
    def close_selected(self, request, queryset):
        from .services import qualification

        for run_id in sorted(queryset.values_list("pk", flat=True)):
            qualification.close_run(run_id, actor=request.user.get_username(), reason="closed by operator")


@admin.register(Reservation)
class ReservationAdmin(ReadOnlyAdmin):
    list_display = ("order", "status", "created_at", "released_at")
    list_filter = ("status",)


@admin.register(RecoveryAttempt)
class RecoveryAttemptAdmin(ReadOnlyAdmin):
    list_display = ("deal", "state", "delivery_status", "transport", "is_simulated", "authorized_at", "lookup_count")
    list_filter = ("state", "delivery_status", "is_simulated")


@admin.register(EscalationCase)
class EscalationCaseAdmin(ReadOnlyAdmin):
    list_display = ("reference", "deal", "reason", "status", "handoff_status", "handoff_simulated", "created_at")
    list_filter = ("status", "reason", "handoff_status")
    actions = ["mark_resolved"]

    def has_change_permission(self, request, obj=None):
        # Needed for the action; the change form itself shows no editable fields.
        return obj is None and request.user.has_perm("recovery.change_escalationcase")

    @admin.action(description="Mark resolved (retailer handled the exception)", permissions=["change"])
    def mark_resolved(self, request, queryset):
        # Sorted ids; each case goes through the service (shared lock order).
        for case_id in sorted(queryset.values_list("pk", flat=True)):
            escalation.resolve_case(case_id, actor=request.user.get_username())


@admin.register(BusinessEvent)
class BusinessEventAdmin(ReadOnlyAdmin):
    list_display = ("created_at", "kind", "deal", "source", "is_simulated")
    list_filter = ("kind", "is_simulated")


@admin.register(RecoveryControl)
class RecoveryControlAdmin(admin.ModelAdmin):
    list_display = ("id", "automation_enabled", "updated_at")

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
