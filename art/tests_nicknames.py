from django.urls import reverse

from . import history
from .tests_estafa_notifications import EstafaNotificationsBase


class NicknamesOnArtScreensTest(EstafaNotificationsBase):
    """Las pantallas de arte muestran cómo le dicen a cada persona, no su nombre completo."""

    def setUp(self):
        super().setUp()
        self.contact.last_name = 'Rebrij'
        self.contact.save()
        self.contact.profile.nickname = 'Caru'
        self.contact.profile.save()
        self.artwork = self.artwork()

    def test_review_history_uses_nickname(self):
        history.log(self.artwork, history.STATUS, self.contact, 'Aprobó la inscripción', 'Genial!')
        self.client.force_login(self.contact)
        response = self.client.get(reverse('artwork_review', args=[self.event.slug, self.artwork.pk]))
        self.assertContains(response, '<strong>Caru</strong> aprobó la inscripción', html=False)
        self.assertNotContains(response, '<strong>Caro Rebrij</strong>')

    def test_team_sees_contact_nickname(self):
        self.client.force_login(self.owner)
        response = self.client.get(reverse('artwork_edit', args=[self.artwork.pk]))
        self.assertContains(response, '<strong>Caru</strong>')
        self.assertNotContains(response, 'Caro Rebrij')
