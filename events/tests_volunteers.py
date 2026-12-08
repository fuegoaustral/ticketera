from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from logros.tests import _make_event, _make_order, _make_ticket, _make_ticket_type, _make_user
from user_profile.forms import VolunteeringForm


class VolunteeringFormCaosTests(TestCase):
    def setUp(self):
        self.user = _make_user('caos-form')
        self.event = _make_event()
        self.ticket = _make_ticket(self.user, self.event, _make_order(self.user, self.event), is_used=False)

    def _form(self, **data):
        return VolunteeringForm(data={k: 'on' for k, v in data.items() if v}, instance=self.ticket)

    def test_caos_requires_armado_or_desarme(self):
        form = self._form(volunteer_umpalumpa=True)
        self.assertFalse(form.is_valid())
        self.assertIn('volunteer_umpalumpa', form.errors)

    def test_caos_with_armado_and_desarme(self):
        form = self._form(volunteer_umpalumpa=True, volunteer_caos_armado=True, volunteer_caos_desarme=True)
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.ticket.refresh_from_db()
        self.assertTrue(self.ticket.volunteer_umpalumpa)
        self.assertTrue(self.ticket.volunteer_caos_armado)
        self.assertTrue(self.ticket.volunteer_caos_desarme)

    def test_without_caos_sub_toggles_are_cleared(self):
        form = self._form(volunteer_ranger=True, volunteer_caos_desarme=True)
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.ticket.refresh_from_db()
        self.assertTrue(self.ticket.volunteer_ranger)
        self.assertFalse(self.ticket.volunteer_umpalumpa)
        self.assertFalse(self.ticket.volunteer_caos_desarme)


class VolunteersSummaryAdminTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser('vol-admin', 'vol-admin@example.com', 'pass')
        self.event = _make_event()
        ticket_type = _make_ticket_type(self.event)

        def ticket(username, **roles):
            user = _make_user(username)
            return _make_ticket(user, self.event, _make_order(user, self.event),
                                ticket_type=ticket_type, is_used=False, **roles)

        ticket('vol-ranger', volunteer_ranger=True)
        ticket('vol-armado', volunteer_umpalumpa=True, volunteer_caos_armado=True)
        ticket('vol-both', volunteer_umpalumpa=True, volunteer_caos_armado=True,
               volunteer_caos_desarme=True, volunteer_mad=True)
        ticket('vol-legacy', volunteer_umpalumpa=True)
        ticket('no-vol')

    def test_summary_counts(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse('admin:event_volunteers_summary'), {'event_id': self.event.id})
        self.assertEqual(response.status_code, 200)
        summary = response.context['summary']
        self.assertEqual(summary['total'], 4)
        self.assertEqual(summary['count_ranger'], 1)
        self.assertEqual(summary['count_caos'], 3)
        self.assertEqual(summary['count_caos_armado'], 2)
        self.assertEqual(summary['count_caos_desarme'], 1)
        self.assertEqual(summary['count_caos_sin_especificar'], 1)
        self.assertEqual(summary['count_mad'], 1)
        self.assertEqual(len(response.context['volunteers']), 4)

    def test_role_filter_and_csv(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse('admin:event_volunteers_summary'),
                                   {'event_id': self.event.id, 'role': 'caos_desarme'})
        self.assertEqual([v['roles'] for v in response.context['volunteers']],
                         ['CAOS (Armado / Desarme), MAD'])

        csv_response = self.client.get(reverse('admin:export_volunteers_csv'),
                                       {'event_id': self.event.id, 'role': 'caos_armado'})
        lines = csv_response.content.decode().strip().splitlines()
        self.assertEqual(len(lines), 3)  # header + 2

    def test_requires_permission(self):
        staff = User.objects.create_user('staff', 'staff@example.com', 'pass', is_staff=True)
        self.client.force_login(staff)
        response = self.client.get(reverse('admin:event_volunteers_summary'))
        self.assertEqual(response.status_code, 403)
