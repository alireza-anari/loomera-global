"""Exit C: provider admission, privacy and role continuity on isolated fixtures."""
import logging
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import authenticate
from django.test import SimpleTestCase, TestCase, override_settings

from apps.accounts.models import CustomUser, Customer, SalonManager, Stylist
from apps.accounts.services.phone_auth import smsir_destination
from apps.accounts.services.sms import format_smsir_mobile, send_otp_sms, SMSConfigurationError
from apps.api.v1.auth_serializers import user_role_flags
from apps.main.sentry_privacy import sentry_before_send, sentry_before_breadcrumb
from apps.notifications import delivery as unified
from apps.notifications.models import NotificationDeliveryStatus
from apps.notifications.smsir_transactional import send_smsir_transactional
from apps.orders import notification_delivery as appointment
from loomera.logging_utils import (
    SensitiveDataMaskingFilter, mask_mobile, sanitize_text, sanitize_value,
)

IR = "09123456789"
ALIAS = "+989123456789"
FOREIGN = "+447400123456"


class Phase7ProviderAdmissionTests(SimpleTestCase):
    def test_iran_aliases_keep_existing_provider_wire_format(self):
        for number in (IR, ALIAS, "00989123456789", "989123456789",
                       "۹۱۲۳۴۵۶۷۸۹", "+98 912-345-6789"):
            with self.subTest(number=number):
                self.assertEqual(smsir_destination(number), IR)
                self.assertEqual(format_smsir_mobile(number), "9123456789")

    def test_no_foreign_or_malformed_destination_can_be_simulated_or_sent(self):
        for enabled in (False, True):
            with self.settings(LOOMERA_CANONICAL_PASSWORD_LOGIN=enabled,
                               SMS_OTP_ENABLED=False):
                for value in (FOREIGN, "00447400123456", "+44 7400 123456",
                              "x09123456789", "+09x123456789", "98000000001"):
                    with self.subTest(value=value, flag=enabled):
                        self.assertEqual(smsir_destination(value), "")
                        with self.assertRaises(SMSConfigurationError):
                            format_smsir_mobile(value)
                        result = send_otp_sms(value, "123456", purpose="signup")
                        self.assertFalse(result.success)
                        self.assertFalse(result.simulated)
                        self.assertEqual(result.error_code, "unsupported_destination")

    @override_settings(SMS_PROVIDER="smsir", SMSIR_BULK_NOTIFICATIONS_ENABLED=True,
                       SMSIR_TRANSACTIONAL_TEMPLATES_ENABLED=True)
    def test_direct_provider_adapters_never_send_or_fall_back_for_foreign(self):
        with (
            patch("apps.notifications.delivery.urllib.request.urlopen") as network,
            patch("apps.notifications.smsir_transactional.requests.post") as verify,
        ):
            status, response, error = unified._send_smsir(mobile=FOREIGN, message="fixture")
            self.assertEqual(status, NotificationDeliveryStatus.PENDING_SETUP)
            self.assertEqual(error, "unsupported_sms_destination")
            result = appointment._send_smsir_bulk(mobile=FOREIGN, message="fixture")
            self.assertEqual(result.status, "pending_setup")
            self.assertEqual(result.meta["reason"], "unsupported_sms_destination")
            result = send_smsir_transactional(
                event_type="booking_created", audience_role="customer", mobile=FOREIGN,
            )
            self.assertIsNotNone(result)
            self.assertEqual(result.status, "pending_setup")
            self.assertEqual(result.error, "unsupported_sms_destination")
        network.assert_not_called()
        verify.assert_not_called()

    @override_settings(SMS_PROVIDER="smsir")
    def test_unified_entry_point_rejects_foreign_even_when_preference_is_enabled(self):
        delivery = SimpleNamespace(recipient=SimpleNamespace(
            user=SimpleNamespace(mobile_number=FOREIGN),
            notification=SimpleNamespace(body="fixture"),
        ))
        with (
            patch.object(unified, "_record_attempt") as record,
            patch.object(unified, "_send_smsir") as send,
        ):
            unified.deliver_sms(delivery)
        send.assert_not_called()
        self.assertEqual(record.call_args.kwargs["error"], "unsupported_sms_destination")
        self.assertNotIn(FOREIGN, str(record.call_args.kwargs))

    @override_settings(SMS_PROVIDER="smsir")
    def test_appointment_entry_point_rejects_foreign_before_attempt_and_fallback(self):
        notification = SimpleNamespace(pk=17)
        with (
            patch.object(appointment.AppointmentNotification.objects, "select_related") as select,
            patch.object(appointment, "_customer_opted_out_sms", return_value=False),
            patch.object(appointment, "_stylist_opted_out_sms", return_value=False),
            patch.object(appointment, "_target_user", return_value=SimpleNamespace(mobile_number=FOREIGN)),
            patch.object(appointment, "_save_delivery_result") as save,
            patch.object(appointment, "_increment_attempt") as increment,
            patch.object(appointment, "send_smsir_transactional") as verify,
            patch.object(appointment, "_send_smsir_bulk") as bulk,
        ):
            select.return_value.get.return_value = notification
            appointment.deliver_sms_notification(notification)
        increment.assert_not_called()
        verify.assert_not_called()
        bulk.assert_not_called()
        result = save.call_args.args[1]
        self.assertEqual(result.status, "pending_setup")
        self.assertEqual(result.meta, {"reason": "unsupported_sms_destination"})


class Phase7PhonePrivacyTests(SimpleTestCase):
    def test_explicit_international_numbers_redacted_in_nested_logs(self):
        for value in (FOREIGN, ALIAS, "+44 7400-123456", "+۴۴۷۴۰۰۱۲۳۴۵۶",
                      "+١٢٠٢٥٥٥٠١٠٠", "+1234567890123456789"):
            with self.subTest(value=value):
                self.assertEqual(mask_mobile(value), "[REDACTED_PHONE]")
                self.assertEqual(sanitize_text("phone=" + value), "phone=[REDACTED_PHONE]")
                self.assertEqual(sanitize_value({"nested": [value]}),
                                 {"nested": ["[REDACTED_PHONE]"]})
                record = logging.LogRecord("fixture", logging.INFO, "", 1,
                                           "phone=%s", (value,), None)
                SensitiveDataMaskingFilter().filter(record)
                self.assertEqual(record.getMessage(), "phone=[REDACTED_PHONE]")
        self.assertEqual(mask_mobile(IR), "0912***789")
        self.assertEqual(sanitize_text("order=42"), "order=42")

    def test_sentry_message_breadcrumb_and_nested_payload_redact_explicit_numbers(self):
        event = {"message": "failed " + FOREIGN,
                 "extra": {"detail": [ALIAS], "mobile": FOREIGN}}
        cleaned = sentry_before_send(event, None)
        self.assertEqual(cleaned["message"], "failed [REDACTED_PHONE]")
        self.assertEqual(cleaned["extra"]["detail"], ["[REDACTED_PHONE]"])
        self.assertEqual(cleaned["extra"]["mobile"], "[REDACTED]")
        self.assertEqual(sentry_before_breadcrumb({"message": FOREIGN}, None)["message"],
                         "[REDACTED_PHONE]")


@override_settings(LOOMERA_CANONICAL_PASSWORD_LOGIN=True)
class Phase7RoleContinuityTests(TestCase):
    def test_legacy_canonical_aliases_keep_all_existing_roles_without_creating_new_ones(self):
        user = CustomUser.objects.create_user(mobile_number=IR, password="Fixture-Only!42")
        user.is_active = True
        user.save(update_fields=["is_active"])
        Customer.objects.create(user=user)
        SalonManager.objects.create(user=user, is_active=True)
        Stylist.objects.create(user=user, is_active=True)
        expected = user_role_flags(user)
        for value in (IR, ALIAS, "00989123456789"):
            authenticated = authenticate(username=value, password="Fixture-Only!42")
            self.assertEqual(authenticated.pk, user.pk)
            self.assertEqual(user_role_flags(authenticated), expected)
        self.assertTrue(expected["is_customer"])
        self.assertTrue(expected["is_stylist"])
        self.assertTrue(expected["is_salon_manager"])
        self.assertFalse(expected["is_staff"])
        self.assertFalse(expected["is_superuser"])
        self.assertEqual(Customer.objects.count(), 1)
        self.assertEqual(SalonManager.objects.count(), 1)
        self.assertEqual(Stylist.objects.count(), 1)
        self.assertEqual(CustomUser.objects.count(), 1)
