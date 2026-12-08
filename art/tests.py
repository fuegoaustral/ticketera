import re
from datetime import date, datetime, timedelta
from decimal import Decimal
from importlib import import_module
from unittest.mock import patch

from allauth.account.models import EmailAddress
from auditlog.models import LogEntry
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, transaction
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from django.contrib.messages import get_messages

from .forms import (
    ArtworkContactForm, ArtworkForm, ArtworkGrantItemForm, ArtworkPhotoUploadForm, ArtworkProviderForm, ArtworkReviewForm,
)
from .estafa import ESTAFA_SLUG
from .reminders import send_art_reminders
from .steps import artwork_steps, next_step
from .models import (
    ArtProgram, Artwork, ArtworkGrantItem,
    ArtworkCheckoutPhoto, ArtworkPhoto, ArtworkProvider,
    ArtworkProviderVehicle,
)
from events.models import Event
from tickets.models import NewTicket, Order, OrderTicket, TicketType
from teams.models import Team, TeamMembership
from user_profile.models import Profile


class ArtworkFlowTest(TestCase):
    @staticmethod
    def image(name):
        return SimpleUploadedFile(name, b'GIF87a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;', content_type='image/gif')

    def setUp(self):
        now = timezone.now()
        self.owner = User.objects.create_user(username='artista', email='artista@example.com')
        self.collaborator = User.objects.create_user(username='colab', email='colab@example.com')
        self.admin = User.objects.create_user(username='coord', email='coord@example.com')
        self.stranger = User.objects.create_user(username='otra', email='otra@example.com')
        for index, user in enumerate((self.owner, self.collaborator, self.admin, self.stranger), start=1):
            user.profile.document_number = f'1000000{index}'
            user.profile.phone = f'+54911000000{index:02d}'
            user.profile.profile_completion = Profile.COMPLETE
            user.profile.save()
        Event.objects.filter(is_main=True).update(is_main=False)
        self.event = Event.objects.create(
            name='FA Carnaval', slug='fa-carnaval', active=True, is_main=True,
            start=now + timedelta(days=20), end=now + timedelta(days=24),
            transfers_enabled_until=now + timedelta(days=10), header_image='events/heros/no-image.jpg', title='FA', description='Evento',
            has_volunteers=True,
        )
        # self.admin coordina Arte como miembro de ESTAFA, no como admin del evento.
        TeamMembership.objects.create(
            team=Team.objects.get(slug=ESTAFA_SLUG), user=self.admin, started_on=now.date() - timedelta(days=30),
        )
        self.program = ArtProgram.objects.create(
            event=self.event, is_current=True, grants_enabled=True,
            registration_opens=now - timedelta(days=30), registration_closes=now - timedelta(days=1),
            grant_opens=now - timedelta(days=30), grant_deadline=now + timedelta(days=2),
            proposal_deadline=now + timedelta(days=2),
            grant_report_deadline=now + timedelta(days=30),
        )

    def artwork_form(self, data, artwork=None, actor=None):
        artwork = artwork or Artwork(event=self.event, owner=self.owner)
        return ArtworkForm(
            data,
            instance=artwork,
            program=self.program,
            owner=artwork.owner,
            actor=actor or self.owner,
        )

    def complete_profile(self, user):
        user.profile.document_number = f'2000000{user.pk}'
        user.profile.phone = f'+54911100000{user.pk:02d}'
        user.profile.profile_completion = Profile.COMPLETE
        user.profile.save()
        return user

    def test_estafa_access_is_for_active_members_on_fuego_austral_events(self):
        dashboard_url = reverse('art_admin_dashboard', args=[self.event.slug])
        event_admin = self.complete_profile(User.objects.create_user(username='evadmin', email='evadmin@example.com'))
        self.event.admins.add(event_admin)
        self.client.force_login(event_admin)
        self.assertEqual(self.client.get(dashboard_url).status_code, 403)
        self.assertEqual(self.client.get(reverse('estafa_home')).status_code, 403)

        former = self.complete_profile(User.objects.create_user(username='ex', email='ex@example.com'))
        today = timezone.localdate()
        TeamMembership.objects.create(
            team=Team.objects.get(slug=ESTAFA_SLUG), user=former,
            started_on=today - timedelta(days=400), ended_on=today - timedelta(days=1),
        )
        self.client.force_login(former)
        self.assertEqual(self.client.get(dashboard_url).status_code, 403)

        self.client.force_login(self.admin)
        self.assertRedirects(self.client.get(reverse('estafa_home')), dashboard_url)
        dashboard = self.client.get(dashboard_url)
        self.assertContains(dashboard, 'ESTAFA')
        for removed_filter in ('art-filter-grant', 'art-filter-fire', 'art-filter-sound'):
            self.assertNotContains(dashboard, removed_filter)
        self.assertRedirects(
            self.client.get(f'/mi-fuego/mis-eventos/{self.event.slug}/arte/?status=draft'),
            f'{dashboard_url}?status=draft', status_code=301,
        )
        self.event.has_volunteers = False
        self.event.save(update_fields=['has_volunteers'])
        self.assertEqual(self.client.get(dashboard_url).status_code, 403)

        superuser = User.objects.create_superuser(username='root', email='root@example.com', password='x')
        self.client.force_login(superuser)
        self.assertEqual(self.client.get(dashboard_url).status_code, 200)

    def test_estafa_contact_choices_are_active_members_and_the_current_contact(self):
        artwork = Artwork.objects.create(event=self.event, owner=self.owner, title='Faro')
        self.assertEqual(list(ArtworkContactForm(instance=artwork).fields['estafa_contact'].queryset), [self.admin])
        # Quien dejó ESTAFA sigue siendo el contacto hasta que se elija a otra persona.
        artwork.estafa_contact = self.stranger
        self.assertEqual(
            set(ArtworkContactForm(instance=artwork).fields['estafa_contact'].queryset), {self.admin, self.stranger},
        )
        self.assertNotIn('estafa_contact', self.artwork_form({}, artwork=artwork, actor=self.admin).fields)

    @patch('art.views.send_mail')
    def test_estafa_assigns_a_contact_the_team_sees(self, send_mail):
        contact = self.complete_profile(User.objects.create_user(
            username='juana', email='juana@example.com', first_name='Juana', last_name='Coord',
        ))
        TeamMembership.objects.create(team=Team.objects.get(slug=ESTAFA_SLUG), user=contact, started_on=timezone.localdate())
        artwork = Artwork.objects.create(event=self.event, owner=self.owner, title='Faro')
        artwork.collaborators.add(self.collaborator)
        contact_url = reverse('artwork_contact', args=[self.event.slug, artwork.pk])
        edit_url = reverse('artwork_edit', args=[artwork.pk])
        self.client.force_login(self.owner)
        self.assertNotContains(self.client.get(edit_url), 'Tu contacto en ESTAFA')

        self.assertEqual(self.client.post(contact_url, {'estafa_contact': self.admin.pk}).status_code, 403)
        artwork.refresh_from_db()
        self.assertIsNone(artwork.estafa_contact)

        self.client.force_login(self.admin)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(contact_url, {'estafa_contact': contact.pk})
        self.assertRedirects(response, reverse('artwork_review', args=[self.event.slug, artwork.pk]))
        artwork.refresh_from_db()
        self.assertEqual(artwork.estafa_contact, contact)
        # Sólo se avisa al equipo de la instalación; responder le escribe al contacto.
        send_mail.assert_called_once()
        sent = send_mail.call_args.kwargs
        self.assertEqual(sent['template_name'], 'art_contact_assigned')
        self.assertEqual(set(sent['recipient_list']), {'artista@example.com', 'colab@example.com'})
        self.assertEqual(sent['headers'], {'Reply-To': 'Juana Coord <juana@example.com>'})
        self.assertContains(self.client.get(reverse('art_admin_dashboard', args=[self.event.slug])), '<td class="art-proposal-col art-col-contact">Juana Coord</td>', html=True)

        # Guardar el mismo contacto no vuelve a avisar.
        send_mail.reset_mock()
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(contact_url, {'estafa_contact': contact.pk})
        send_mail.assert_not_called()

        self.client.force_login(contact)
        dashboard = self.client.get(reverse('art_admin_dashboard', args=[self.event.slug]))
        # Al entrar, quien tiene propuestas asignadas ve las suyas.
        self.assertEqual(list(dashboard.context['artworks']), [artwork])
        self.assertEqual(dashboard.context['selected_contact'], 'me')

        self.client.force_login(self.collaborator)
        response = self.client.get(edit_url)
        self.assertContains(response, 'Tu contacto en ESTAFA')
        self.assertContains(response, '<strong>Juana Coord</strong>')
        self.assertContains(response, 'href="mailto:juana@example.com"')
        self.assertNotContains(response, 'name="estafa_contact"')
        mine = self.client.get(reverse('art_dashboard'))
        self.assertContains(mine, '<span class="text-muted">Contacto de ESTAFA:</span> Juana Coord')
        self.assertNotContains(mine, 'Responsable:')
        self.assertNotContains(mine, 'Instalación inscripta')

        self.client.force_login(self.admin)
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(contact_url, {'estafa_contact': ''})
        send_mail.assert_not_called()
        artwork.refresh_from_db()
        self.assertIsNone(artwork.estafa_contact)
        self.assertContains(self.client.get(reverse('art_admin_dashboard', args=[self.event.slug])), '<td class="art-proposal-col art-col-contact"><span class="text-muted">Sin contacto</span></td>', html=True)

        self.client.post(contact_url, {'estafa_contact': self.stranger.pk})
        artwork.refresh_from_db()
        self.assertIsNone(artwork.estafa_contact)

    def test_participant_dashboard_has_no_coordination_content(self):
        Artwork.objects.create(event=self.event, owner=self.owner, title='Instalación ajena')
        self.client.force_login(self.admin)
        response = self.client.get(reverse('art_dashboard'))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'Instalación ajena')
        self.assertNotContains(response, 'Instalaciones para revisar')
        self.assertContains(response, 'Todavía no tenés propuestas de Arte.')

    def test_primary_fields_are_associated_with_artwork_form(self):
        form = self.artwork_form({})
        self.assertNotIn('kind', form.fields)
        self.assertEqual(form.fields['public_description'].max_length, 200)
        self.assertEqual(form.fields['public_description'].widget.attrs['maxlength'], 200)
        for field in form.fields.values():
            self.assertEqual(field.widget.attrs.get('form'), 'artwork-form')

    def open_logistics(self):
        self.program.logistics_opens = timezone.now() - timedelta(hours=1)
        self.program.save(update_fields=['logistics_opens'])

    def open_registration(self):
        self.program.registration_closes = timezone.now() + timedelta(days=1)
        self.program.save(update_fields=['registration_closes'])

    def test_new_artwork_form_is_blank_until_the_first_valid_save(self):
        self.open_registration()
        self.client.force_login(self.owner)
        url = reverse('artwork_create', args=[self.event.slug])
        for _ in range(3):
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Podés cambiar el nombre cuando quieras.')
        self.assertContains(response, 'Guardá la propuesta para subir archivos.')
        self.assertFalse(Artwork.objects.exists())

        response = self.client.post(url, {'title': '', 'action': 'save'})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['form'].has_error('title'))
        self.assertFalse(Artwork.objects.exists())

    def test_public_submission_requires_only_title_and_is_planned(self):
        self.open_registration()
        incomplete = self.artwork_form({})
        self.assertFalse(incomplete.is_valid())
        self.client.force_login(self.owner)
        response = self.client.post(reverse('artwork_create', args=[self.event.slug]), {
            'kind': Artwork.Kind.POPUP, 'title': 'Faro',
        })
        artwork = Artwork.objects.get(owner=self.owner)
        self.assertRedirects(response, reverse('artwork_edit', args=[artwork.pk]))
        self.assertEqual(artwork.event, self.event)
        self.assertEqual(artwork.kind, Artwork.Kind.PLANNED)
        self.assertEqual(artwork.status, Artwork.Status.PENDING)
        self.assertEqual(artwork.proposal, '')
        self.assertEqual(artwork.operations_group.lider, self.owner)

    def test_first_save_creates_a_draft(self):
        self.open_registration()
        self.client.force_login(self.owner)
        response = self.client.post(reverse('artwork_create', args=[self.event.slug]), {
            'title': 'Borrador', 'action': 'save',
        })
        artwork = Artwork.objects.get(owner=self.owner)
        self.assertRedirects(response, reverse('artwork_edit', args=[artwork.pk]))
        self.assertEqual(artwork.title, 'Borrador')
        self.assertEqual(artwork.status, Artwork.Status.PENDING)
        self.assertEqual([str(message) for message in get_messages(response.wsgi_request)], [
            'La propuesta de Arte quedó inscripta. Queda pendiente de aprobación por ESTAFA. '
            'Podés seguir modificándola libremente a medida que la instalación avance.',
        ])

    def test_save_keeps_the_status_and_confirms_the_changes(self):
        artwork = Artwork.objects.create(event=self.event, owner=self.owner, title='Faro')
        self.client.force_login(self.owner)
        response = self.client.post(reverse('artwork_edit', args=[artwork.pk]), {
            'title': 'Borrador', 'expected_version': artwork.version, 'action': 'save',
        })

        self.assertRedirects(response, reverse('art_dashboard'))
        artwork.refresh_from_db()
        self.assertEqual(artwork.title, 'Borrador')
        self.assertEqual(artwork.status, Artwork.Status.PENDING)
        self.assertEqual([str(message) for message in get_messages(response.wsgi_request)], ['Cambios guardados.'])

    def test_estafa_edits_another_persons_artwork_from_within_estafa(self):
        artwork = Artwork.objects.create(event=self.event, owner=self.owner, title='Faro')
        artwork.collaborators.add(self.collaborator)
        url = reverse('artwork_edit', args=[artwork.pk])
        review_url = reverse('artwork_review', args=[self.event.slug, artwork.pk])
        notice = 'Estás viendo la propuesta de Arte de <strong>artista@example.com</strong> como ESTAFA.'

        for user in (self.owner, self.collaborator):
            self.client.force_login(user)
            page = self.client.get(url)
            self.assertNotContains(page, notice, html=False)
            self.assertContains(page, 'Volver a Arte')
            self.assertContains(page, 'ESTAFA está revisando tu inscripción.')

        self.client.force_login(self.admin)
        page = self.client.get(url)
        self.assertContains(page, notice, html=False)
        self.assertContains(page, f'href="{review_url}"><i class="fas fa-arrow-left me-1" aria-hidden="true"></i> Volver a ESTAFA')
        self.assertContains(page, 'Menú de ESTAFA')
        self.assertNotContains(page, 'ESTAFA está revisando tu inscripción.')

        response = self.client.post(url, {'title': 'Faro nuevo', 'expected_version': artwork.version, 'action': 'save'})
        self.assertRedirects(response, review_url, fetch_redirect_response=False)
        artwork.refresh_from_db()
        self.assertEqual(artwork.title, 'Faro nuevo')
        entry = LogEntry.objects.get_for_object(artwork).filter(action=LogEntry.Action.UPDATE).latest('timestamp')
        self.assertEqual(entry.actor, self.admin)

        # ESTAFA sólo coordina Fuego Austral; en otros eventos, sólo superusers.
        self.event.has_volunteers = False
        self.event.save(update_fields=['has_volunteers'])
        self.assertEqual(self.client.get(url).status_code, 404)
        self.client.force_login(User.objects.create_superuser(username='root', email='root@example.com', password='x'))
        self.assertContains(self.client.get(url), notice, html=False)

    def test_save_confirmation_is_rendered_in_an_accessible_status_line(self):
        artwork = Artwork.objects.create(event=self.event, owner=self.owner, title='Faro')
        self.client.force_login(self.owner)
        response = self.client.post(reverse('artwork_edit', args=[artwork.pk]), {
            'title': 'Faro', 'expected_version': artwork.version, 'action': 'save',
        }, follow=True)

        self.assertContains(response, 'role="status" aria-live="polite"')
        self.assertContains(response, 'Cambios guardados.')
        self.assertNotContains(response, 'Guardar borrador')
        self.assertNotContains(response, 'Guardar y enviar propuesta')
        self.assertNotContains(self.client.get(reverse('artwork_edit', args=[artwork.pk])), 'Cambios guardados.')

    def test_saving_a_fire_artwork_requires_its_safety_details(self):
        artwork = Artwork.objects.create(event=self.event, owner=self.owner, title='Faro')
        self.client.force_login(self.owner)
        response = self.client.post(reverse('artwork_edit', args=[artwork.pk]), {
            'title': 'Faro', 'uses_fire': 'on', 'expected_version': artwork.version,
        })

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['form'].has_error('extinguishing_plan'))
        artwork.refresh_from_db()
        self.assertFalse(artwork.uses_fire)

    def test_program_image_shows_on_the_art_home(self):
        self.client.force_login(self.owner)
        url = reverse('art_dashboard')
        self.assertNotContains(self.client.get(url), 'art-program-image" src')
        self.program.image.name = 'art/programs/banner.jpg'
        self.program.save(update_fields=['image'])
        self.assertContains(self.client.get(url), 'class="art-program-image mb-4" src="/media/art/programs/banner.jpg"')

    def test_shared_art_links_preview_the_current_program(self):
        self.event.description = 'La convocatoria de Arte de Fuego Austral'
        self.event.save(update_fields=['description'])
        self.program.image.name = 'art/programs/banner.jpg'
        self.program.save(update_fields=['image'])
        image = f"{settings.APP_URL.rstrip('/')}/media/art/programs/banner.jpg"
        login = self.client.get(settings.LOGIN_URL + '?next=' + reverse('art_dashboard'))
        self.assertContains(login, f'<meta property="og:image" content="{image}">', html=False)
        self.assertContains(login, '<meta property="og:description" content="La convocatoria de Arte de Fuego Austral">', html=False)
        self.client.force_login(self.owner)
        self.assertContains(self.client.get(reverse('art_dashboard')), f'og:image" content="{image}"')
        # El texto para compartir de la convocatoria reemplaza la descripción del evento.
        self.program.share_description = 'Sumá tu propuesta de Arte'
        self.program.share_title = 'Convocatoria de Arte 2027'
        self.program.save(update_fields=['share_description', 'share_title'])
        page = self.client.get(reverse('art_dashboard'))
        self.assertContains(page, '<meta property="og:title" content="Convocatoria de Arte 2027">', html=False)
        self.assertContains(page, '<meta name="twitter:title" content="Convocatoria de Arte 2027">', html=False)
        self.assertContains(page, '<meta property="og:description" content="Sumá tu propuesta de Arte">', html=False)
        self.assertNotContains(page, 'La convocatoria de Arte de Fuego Austral')
        # {cierre} toma la fecha de cierre de inscripción de la base.
        self.program.share_description = 'Tenés tiempo hasta el {cierre}'
        self.program.registration_closes = timezone.make_aware(datetime(2026, 12, 21, 23, 59))
        self.program.save(update_fields=['share_description', 'registration_closes'])
        page = self.client.get(reverse('art_dashboard'))
        self.assertContains(page, '<meta property="og:description" content="Tenés tiempo hasta el 21/12">', html=False)
        # Fuera de Arte, la vista previa sigue siendo la del evento.
        self.client.logout()
        self.assertNotContains(self.client.get(settings.LOGIN_URL), 'art/programs/banner.jpg')

    def test_sound_power_needs_its_unit(self):
        artwork = Artwork.objects.create(event=self.event, owner=self.owner, title='Faro')
        self.client.force_login(self.owner)
        url = reverse('artwork_edit', args=[artwork.pk])
        response = self.client.post(url, {'title': 'Faro', 'uses_sound': 'on', 'sound_power': '1200', 'expected_version': artwork.version})
        self.assertContains(response, 'Aclará la unidad: watts (W) o decibeles (dB).')
        for value in ('1200W', '1,2 kW', '100 dB', '1200 watts y 100 decibeles'):
            artwork.refresh_from_db()
            response = self.client.post(url, {'title': 'Faro', 'uses_sound': 'on', 'sound_power': value, 'expected_version': artwork.version})
            self.assertEqual(response.status_code, 302, value)
            artwork.refresh_from_db()
            self.assertEqual(artwork.sound_power, value)

    def test_creation_can_include_safety_budget_gallery_and_team(self):
        self.program.registration_closes = timezone.now() + timedelta(days=1)
        self.program.save(update_fields=['registration_closes'])
        self.client.force_login(self.owner)
        self.client.post(reverse('artwork_create', args=[self.event.slug]), {'title': 'Faro'})
        artwork = Artwork.objects.get(owner=self.owner)
        self.open_logistics()
        editor = self.client.get(reverse('artwork_edit', args=[artwork.pk]))
        self.assertContains(editor, 'Agregar proveedor')
        self.assertContains(editor, 'Agregar vehículo', count=0)
        response = self.client.post(reverse('artwork_edit', args=[artwork.pk]), {
            'title': 'Faro', 'uses_fire': 'on', 'fire_details': 'Leña controlada',
            'extinguishing_plan': 'Matafuegos ABC', 'safety_responsible_email': self.collaborator.email,
            'expected_version': artwork.version,
        })
        self.assertEqual(response.status_code, 302)
        artwork.refresh_from_db()
        self.client.post(reverse('grant_item_create', args=[artwork.pk, 'budget']), {
            'item_type': 'materials', 'concept': 'Hierro', 'amount': '1500',
        })
        self.client.post(reverse('artwork_file_upload', args=[artwork.pk]), {'files': self.image('inicio.gif')})
        self.client.post(reverse('artwork_team_add', args=[artwork.pk]), {'identifier': '10000002'})
        self.assertEqual(artwork.safety_responsible, self.collaborator)
        self.assertEqual(artwork.grant_items.count(), 1)
        self.assertEqual(artwork.files.count(), 1)
        self.assertEqual(
            set(artwork.team_members().values_list('user__email', flat=True)),
            {self.owner.email, self.collaborator.email},
        )

    def steps_by_key(self, artwork):
        return {step.key: step for step in artwork_steps(artwork, self.program)}

    def test_open_understanding_letter_step_links_the_declaration_pdf(self):
        artwork = Artwork.objects.create(event=self.event, owner=self.owner, title='Faro')
        self.client.force_login(self.owner)
        response = self.client.get(reverse('artwork_edit', args=[artwork.pk]))
        self.assertContains(response, 'href="https://fuegoaustral.org/files/DE_Unificada_2027.pdf"')

    def test_details_step_asks_for_transport_and_support_camp_without_requiring_them(self):
        artwork = Artwork.objects.create(event=self.event, owner=self.owner, title='Faro')
        self.client.force_login(self.owner)
        response = self.client.get(reverse('artwork_edit', args=[artwork.pk]))
        self.assertContains(response, '¿Pensaste cómo vas a trasladarla hasta Tandil?')
        self.assertContains(response, '¿Querés un camp soporte para tu obra?')
        missing = self.steps_by_key(artwork)['detalles'].missing
        self.assertNotIn('Traslado hasta Tandil', missing)
        self.assertEqual(missing, ['Descripción', 'Dimensiones', 'Materiales'])

    def test_steps_follow_only_the_program_dates(self):
        artwork = Artwork.objects.create(event=self.event, owner=self.owner, title='Faro')
        # Las fechas del evento son para los bonos: aunque ya haya empezado, no cierran ni abren pasos.
        self.event.start = timezone.now() - timedelta(hours=1)
        self.event.save(update_fields=['start'])
        steps = self.steps_by_key(artwork)
        self.assertEqual(list(steps), ['detalles', 'equipo', 'desplegable', 'carta', 'ingreso', 'galeria', 'checkout'])
        self.assertEqual(steps['detalles'].state, 'open')
        self.assertEqual(steps['detalles'].missing, ['Descripción', 'Dimensiones', 'Materiales'])
        # Sin cierre, el paso queda abierto y no anuncia fecha.
        self.assertIsNone(steps['desplegable'].deadline)
        self.assertEqual(steps['desplegable'].when, 'Abierto')
        self.assertEqual(steps['equipo'].when, 'Abierto')
        self.assertEqual(steps['carta'].state, 'open')
        # Ingreso anticipado espera la fecha de ESTAFA y nunca la anuncia.
        self.assertEqual(steps['ingreso'].state, 'upcoming')
        self.assertEqual(steps['ingreso'].when, 'Te avisamos cuando se habilite')
        self.program.logistics_opens = timezone.now() + timedelta(days=3)
        self.program.save(update_fields=['logistics_opens'])
        self.assertEqual(self.steps_by_key(artwork)['ingreso'].when, 'Te avisamos cuando se habilite')
        # Sin apertura, galería y checkout esperan la fecha de ESTAFA.
        self.assertEqual(steps['galeria'].state, 'upcoming')
        self.assertEqual(steps['galeria'].when, 'Te avisamos cuando se habilite')
        self.assertEqual(steps['checkout'].state, 'upcoming')
        self.program.guide_deadline = timezone.now() + timedelta(days=5)
        self.program.save(update_fields=['guide_deadline'])
        self.assertEqual(self.steps_by_key(artwork)['desplegable'].deadline, self.program.guide_deadline)

        self.program.proposal_deadline = timezone.now() - timedelta(days=1)
        self.program.save(update_fields=['proposal_deadline'])
        steps = self.steps_by_key(artwork)
        self.assertEqual(steps['detalles'].state, 'closed')
        self.assertEqual(steps['detalles'].missing, [])
        self.assertEqual(next_step(list(steps.values())).key, 'desplegable')

    def test_burning_asks_when_and_with_whom(self):
        artwork = Artwork.objects.create(
            event=self.event, owner=self.owner, title='Faro', proposal='Una pata', dimensions='3 m', materials='Madera',
        )
        self.client.force_login(self.owner)
        response = self.client.post(reverse('artwork_edit', args=[artwork.pk]), {
            'title': 'Faro', 'proposal': 'Una pata', 'dimensions': '3 m', 'materials': 'Madera',
            'burns': 'on', 'expected_version': artwork.version,
        })
        self.assertEqual(response.status_code, 302)
        artwork.refresh_from_db()
        self.assertTrue(artwork.burns)
        self.assertEqual(self.steps_by_key(artwork)['detalles'].missing, ['Cuándo preferís quemarla', 'Si preferirías quemarla sola o con otras obras'])
        response = self.client.post(reverse('artwork_edit', args=[artwork.pk]), {
            'title': 'Faro', 'proposal': 'Una pata', 'dimensions': '3 m', 'materials': 'Madera',
            'burns': 'on', 'burn_preferred_time': 'Sábado a la noche', 'burn_company': Artwork.BurnCompany.SHARED,
            'expected_version': artwork.version,
        })
        self.assertEqual(response.status_code, 302)
        artwork.refresh_from_db()
        self.assertEqual(artwork.burn_company, Artwork.BurnCompany.SHARED)
        self.assertTrue(self.steps_by_key(artwork)['detalles'].complete)

        # La galería usa su propio cierre si ESTAFA lo carga.
        self.program.gallery_deadline = self.event.end + timedelta(days=10)
        self.program.save(update_fields=['gallery_deadline'])
        self.assertEqual(self.steps_by_key(artwork)['galeria'].deadline, self.program.gallery_deadline)

    def test_timeline_shows_open_steps_as_cards_and_the_rest_as_rows(self):
        artwork = Artwork.objects.create(event=self.event, owner=self.owner, title='Faro')
        self.client.force_login(self.owner)
        response = self.client.get(reverse('artwork_edit', args=[artwork.pk]))
        self.assertContains(response, 'Lo próximo')
        self.assertContains(response, 'Completá Detalles de la propuesta')
        self.assertContains(response, '<section class="step-card" id="detalles"', html=False)
        self.assertContains(response, 'Te avisamos cuando se habilite')
        self.assertNotContains(response, 'Agregar proveedor')
        self.assertNotContains(response, 'Editar como ESTAFA')
        self.assertContains(response, 'Guardar primero')

        # ESTAFA ve lo mismo: puede corregir un paso cerrado, pero lo que no se habilitó no lo edita nadie.
        self.client.force_login(self.admin)
        response = self.client.get(reverse('artwork_edit', args=[artwork.pk]))
        self.assertNotContains(response, 'Lo próximo')
        self.assertNotContains(response, 'Editar como ESTAFA')
        self.assertNotContains(response, 'Agregar proveedor')
        self.program.proposal_deadline = timezone.now() - timedelta(days=1)
        self.program.save(update_fields=['proposal_deadline'])
        response = self.client.get(reverse('artwork_edit', args=[artwork.pk]))
        self.assertContains(response, 'Editar como ESTAFA', count=1)
        self.assertContains(response, '<details class="step-estafa-edit">', html=False)
        self.assertContains(response, 'Este paso ya cerró para el equipo.')
        self.assertContains(response, 'Ver lo que envió el equipo')

    @staticmethod
    def step_part(response, key, start='<div class="step-summary">', end=None):
        """El HTML de un paso de la línea de tiempo, desde `start` hasta `end` (o el próximo paso)."""
        html = response.content.decode()
        begin = html.index(f'id="{key}"')
        if end is None:
            stop = min(index for index in (html.find('<li class="steps-item', begin), html.index('</ol>', begin)) if index > 0)
        else:
            stop = html.index(end, begin)
        return html[html.index(start, begin):stop]

    def close_every_step(self):
        past = timezone.now() - timedelta(days=1)
        for name in (
            'proposal_deadline', 'guide_deadline', 'understanding_letter_digital_deadline',
            'understanding_letter_physical_deadline', 'logistics_deadline', 'gallery_deadline', 'checkout_deadline',
        ):
            setattr(self.program, name, past)
        for name in ('logistics_opens', 'gallery_opens', 'checkout_opens'):
            setattr(self.program, name, past - timedelta(days=5))
        self.program.save()

    def test_closed_steps_read_as_text_and_estafa_switches_to_the_form(self):
        artwork = Artwork.objects.create(event=self.event, owner=self.owner, title='Faro', proposal='Una torre de luz')
        self.program.proposal_deadline = timezone.now() - timedelta(days=1)
        self.program.save(update_fields=['proposal_deadline'])
        url = reverse('artwork_edit', args=[artwork.pk])

        # El equipo lee lo que envió: sin campos, sin "Editar como ESTAFA" y con a quién escribirle.
        self.client.force_login(self.owner)
        response = self.client.get(url)
        summary = self.step_part(response, 'detalles')
        self.assertIn('Una torre de luz', summary)
        self.assertContains(response, 'Ver lo que enviaste')
        self.assertContains(response, 'Si necesitás cambiar algo, escribile a ESTAFA.')
        self.assertNotContains(response, 'name="title"')
        self.assertNotContains(response, 'Editar como ESTAFA')

        # ESTAFA: primero el texto y, debajo, el botón que lo cambia por el formulario.
        self.client.force_login(User.objects.create_superuser(username='root', email='root@example.com', password='x'))
        response = self.client.get(url)
        html = response.content.decode()
        closed = html.index('id="detalles"')
        text, toggle, field = (html.index(part, closed) for part in ('Una torre de luz', 'Editar como ESTAFA', 'name="title"'))
        self.assertLess(text, toggle)
        self.assertLess(toggle, field)
        self.assertContains(response, 'Volver al texto')
        self.assertNotContains(response, 'Si necesitás cambiar algo')
        title_input = re.search(r'<input[^>]*name="title"[^>]*>', html).group(0)
        self.assertIn('form="artwork-form"', title_input)

        # Guardar corrige el paso cerrado.
        response = self.client.post(url, {'title': 'Faro nuevo', 'proposal': 'Una torre de luz', 'expected_version': artwork.version})
        self.assertRedirects(response, reverse('artwork_review', args=[self.event.slug, artwork.pk]), fetch_redirect_response=False)
        artwork.refresh_from_db()
        self.assertEqual(artwork.title, 'Faro nuevo')

        # Con errores, el texto muestra lo guardado y el paso queda abierto en el formulario.
        response = self.client.post(url, {
            'title': 'Faro sin guardar', 'proposal': 'Otra cosa', 'uses_fire': 'on', 'expected_version': artwork.version,
        })
        self.assertEqual(response.status_code, 200)
        summary = self.step_part(response, 'detalles', end='<details class="step-estafa-edit"')
        self.assertIn('Faro nuevo', summary)
        self.assertIn('Una torre de luz', summary)
        self.assertNotIn('Faro sin guardar', summary)
        self.assertContains(response, '<details class="step-row step-closed" id="detalles" open>', html=False)
        self.assertContains(response, '<details class="step-estafa-edit" open>', html=False)
        self.assertContains(response, 'value="Faro sin guardar"')

    @patch('art.views.send_mail')
    def test_view_only_members_read_open_steps_as_text(self, send_mail):
        artwork = self.team_artwork()
        artwork.proposal, artwork.public_title = 'Una torre de luz', 'La torre'
        artwork.save(update_fields=['proposal', 'public_title'])
        self.client.post(reverse('artwork_team_add', args=[artwork.pk]), {'identifier': self.collaborator.email})
        self.assertFalse(artwork.can_edit(self.collaborator))

        self.client.force_login(self.collaborator)
        response = self.client.get(reverse('artwork_edit', args=[artwork.pk]))
        self.assertIn('Una torre de luz', self.step_part(response, 'detalles'))
        self.assertIn('La torre', self.step_part(response, 'desplegable'))
        self.assertNotContains(response, 'name="title"')
        self.assertNotContains(response, 'name="public_title"')
        self.assertIsNone(re.search(r'<(input|textarea|select)[^>]*disabled', response.content.decode()))
        self.assertContains(response, 'Podés ver este paso. Para editarlo, pedile permiso a artista@example.com.')
        self.assertNotContains(response, 'Editar como ESTAFA')

        # Quien puede editar sigue viendo el formulario.
        self.client.force_login(self.owner)
        response = self.client.get(reverse('artwork_edit', args=[artwork.pk]))
        self.assertContains(response, 'name="title"')
        self.assertNotContains(response, 'Podés ver este paso')

    @patch('art.views.send_mail')
    def test_step_summaries_show_everything_the_team_completed(self, send_mail):
        artwork = self.team_artwork()
        self.client.post(reverse('artwork_team_add', args=[artwork.pk]), {'identifier': self.collaborator.email})
        self.client.post(reverse('artwork_team_add', args=[artwork.pk]), {'identifier': self.stranger.email})
        artwork.collaborators.add(self.collaborator)
        self.give_ticket(self.owner)
        verified_at = timezone.now() - timedelta(hours=3)
        Artwork.objects.filter(pk=artwork.pk).update(
            proposal='Una torre de luz', technical_needs='Dos enchufes', uses_sound=True, sound_power='1200 W',
            uses_fire=True, fire_details='Antorchas de parafina', extinguishing_plan='Dos matafuegos',
            safety_plan='Perímetro de 3 m', safety_responsible=self.collaborator,
            burns=True, burn_preferred_time='Sábado a la noche', burn_company=Artwork.BurnCompany.SHARED,
            files_url='https://example.com/carpeta',
            assigned_location='Playa norte', placement_notes='Cerca del mar',
            understanding_letter_physical_received=True, understanding_letter_physical_custodian='Juan Pérez',
            checkout_completed=True, checkout_team_responsible=self.owner, checkout_notes='Dejamos todo limpio',
            checkout_requested_at=verified_at - timedelta(hours=2), checkout_staff_notes='Quedaron clavos',
            checkout_verified_at=verified_at, checkout_verified_by=self.admin, status=Artwork.Status.CHECKOUT_VERIFIED,
        )
        group = artwork.operations_group
        group.ingreso_anticipado_amount = group.late_checkout_amount = 1
        group.save(update_fields=['ingreso_anticipado_amount', 'late_checkout_amount'])
        early_day = (timezone.localtime(self.event.start) - timedelta(days=2)).date()
        group.miembros.filter(user=self.owner).update(ingreso_anticipado=True, ingreso_anticipado_fecha=early_day, late_checkout=True)
        provider = ArtworkProvider.objects.create(
            artwork=artwork, company_name='Grúas Sur', contact_first_name='Luz', contact_last_name='Ríos',
            email='logistica@example.com', phone='+5491199999999', service_description='Traslado de estructura',
            for_entry=True, for_exit=False,
            early_entry_at=timezone.now() - timedelta(days=3), early_exit_at=timezone.now() - timedelta(days=3, hours=-8),
        )
        ArtworkProviderVehicle.objects.create(
            provider=provider, plate='AB123CD', make_model='Ford F-4000', driver_name='Mario Gómez',
            driver_document_number='20111222', notes='Entra con acoplado',
        )
        photo = ArtworkCheckoutPhoto.objects.create(artwork=artwork, image=self.image('limpio.gif'), caption='Sin restos')
        self.close_every_step()

        self.client.force_login(self.owner)
        response = self.client.get(reverse('artwork_edit', args=[artwork.pk]))
        detalles = self.step_part(response, 'detalles')
        for text in (
            'Faro', 'Una torre de luz', 'Dos enchufes', '1200 W', 'Antorchas de parafina', 'Dos matafuegos',
            'Perímetro de 3 m', 'colab@example.com', 'Sábado a la noche', 'Junto con otras obras',
            'href="https://example.com/carpeta"', 'No se subieron archivos.',
        ):
            self.assertIn(text, detalles)
        # Lo vacío no se oculta: una raya que se lee "Sin completar".
        self.assertIn(
            '<dt>Dimensiones</dt>\n<dd><span class="text-muted" aria-hidden="true">—</span><span class="visually-hidden">Sin completar</span>',
            detalles,
        )

        # El equipo se edita toda la edición: quien sólo puede ver lo lee como texto.
        self.client.force_login(self.stranger)
        equipo = self.step_part(self.client.get(reverse('artwork_edit', args=[artwork.pk])), 'equipo')
        for text in ('Responsable', 'Puede editar', 'Puede ver', 'otra@example.com', 'Todavía no tiene bono para este evento'):
            self.assertIn(text, equipo)
        self.assertNotIn('Quitar', equipo)

        ingreso = self.step_part(response, 'ingreso')
        for text in (
            f'Ingreso anticipado: {early_day:%d/%m/%Y}', 'Late checkout: Sí', 'Late checkout: No',
            'Grúas Sur', 'Luz Ríos', 'logistica@example.com', '+5491199999999', 'Traslado de estructura',
            'AB123CD', 'Ford F-4000', 'Mario Gómez', '20111222', 'Entra con acoplado',
        ):
            self.assertIn(text, ingreso)
        self.assertNotIn('Eliminar', ingreso)

        checkout = self.step_part(response, 'checkout')
        for text in ('artista@example.com', 'Dejamos todo limpio', photo.image.url, 'Sin restos', 'Verificado por ESTAFA',
                     timezone.localtime(verified_at).strftime('%d/%m/%Y %H:%M')):
            self.assertIn(text, checkout)
        self.assertIn('ESTAFA recibió la copia física', self.step_part(response, 'carta'))

        # Lo que es sólo de ESTAFA no llega al equipo.
        for text in ('Playa norte', 'Cerca del mar', 'Quedaron clavos'):
            self.assertNotContains(response, text)

    def test_nobody_edits_a_step_before_it_opens(self):
        artwork = Artwork.objects.create(event=self.event, owner=self.owner, title='Faro', status=Artwork.Status.ACTIVE)
        self.client.force_login(self.admin)
        provider = {
            'company_name': 'Fletes', 'contact_first_name': 'Luz', 'contact_last_name': 'Ríos',
            'email': 'fletes@example.com', 'phone': '+5491199999999', 'service_description': 'Traslado',
            'for_entry': 'on', 'early_entry_at': '2030-01-01T09:00', 'early_exit_at': '2030-01-01T18:00',
        }
        self.assertEqual(self.client.post(reverse('artwork_provider_create', args=[artwork.pk]), provider).status_code, 403)
        photo = {'stage': ArtworkPhoto.Stage.PROCESS, 'images': self.image('armado.gif')}
        self.assertEqual(self.client.post(reverse('artwork_photo_upload', args=[artwork.pk]), photo).status_code, 403)
        form = self.artwork_form({
            'title': 'Faro', 'checkout_notes': 'Antes de tiempo', 'expected_version': artwork.version,
        }, artwork=artwork, actor=self.admin)
        self.assertTrue(form.fields['checkout_notes'].disabled)
        self.assertFalse(form.is_valid())
        # Un paso cerrado, en cambio, ESTAFA lo puede corregir.
        self.program.proposal_deadline = timezone.now() - timedelta(days=1)
        self.program.save(update_fields=['proposal_deadline'])
        form = self.artwork_form({'title': 'Faro corregido', 'expected_version': artwork.version}, artwork=artwork, actor=self.admin)
        self.assertFalse(form.fields['title'].disabled)
        self.assertTrue(form.is_valid(), form.errors)

    def test_logistics_and_gallery_wait_for_their_dates(self):
        artwork = Artwork.objects.create(event=self.event, owner=self.owner, title='Faro', status=Artwork.Status.ACTIVE)
        self.client.force_login(self.owner)
        provider = {
            'company_name': 'Fletes', 'contact_first_name': 'Luz', 'contact_last_name': 'Ríos',
            'email': 'fletes@example.com', 'phone': '+5491199999999', 'service_description': 'Traslado',
            'for_entry': 'on', 'early_entry_at': '2030-01-01T09:00', 'early_exit_at': '2030-01-01T18:00',
        }
        self.assertEqual(self.client.post(reverse('artwork_provider_create', args=[artwork.pk]), provider).status_code, 403)
        photo = {'stage': ArtworkPhoto.Stage.PROCESS, 'images': self.image('armado.gif')}
        self.assertEqual(self.client.post(reverse('artwork_photo_upload', args=[artwork.pk]), photo).status_code, 403)

        self.open_logistics()
        self.assertEqual(self.client.post(reverse('artwork_provider_create', args=[artwork.pk]), provider).status_code, 302)
        # Que empiece el evento no abre la galería: la abre su fecha, como el cierre de logística.
        self.event.start = timezone.now() - timedelta(hours=1)
        self.event.save(update_fields=['start'])
        photo['images'] = self.image('armado.gif')
        self.assertEqual(self.client.post(reverse('artwork_photo_upload', args=[artwork.pk]), photo).status_code, 403)
        self.program.logistics_deadline = self.program.gallery_opens = timezone.now() - timedelta(minutes=1)
        self.program.save(update_fields=['logistics_deadline', 'gallery_opens'])
        self.assertEqual(self.client.post(reverse('artwork_provider_create', args=[artwork.pk]), provider).status_code, 403)
        photo['images'] = self.image('armado.gif')
        self.assertEqual(self.client.post(reverse('artwork_photo_upload', args=[artwork.pk]), photo).status_code, 302)
        self.assertEqual(artwork.artwork_providers.count(), 1)
        self.assertEqual(artwork.photos.count(), 1)

    def test_proposal_files_accept_images_pdfs_and_videos_only(self):
        artwork = Artwork.objects.create(event=self.event, owner=self.owner, title='Faro')
        self.client.force_login(self.owner)
        url = reverse('artwork_file_upload', args=[artwork.pk])
        pdf = SimpleUploadedFile('plano.pdf', b'%PDF-1.4 plano', content_type='application/pdf')
        video = SimpleUploadedFile('recorrido.MP4', b'video', content_type='video/mp4')
        response = self.client.post(url, {'files': [self.image('boceto.gif'), pdf, video]})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(sorted(artwork.files.values_list('name', flat=True)), ['boceto.gif', 'plano.pdf', 'recorrido.MP4'])
        self.assertEqual(
            {f.name: (f.is_image, f.is_video) for f in artwork.files.all()},
            {'boceto.gif': (True, False), 'plano.pdf': (False, False), 'recorrido.MP4': (False, True)},
        )
        response = self.client.get(reverse('artwork_edit', args=[artwork.pk]))
        self.assertContains(response, 'fa-file-video')

        response = self.client.post(url, {'files': SimpleUploadedFile('notas.docx', b'x')})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'no es una imagen, un PDF ni un video')

        big_video = SimpleUploadedFile('largo.mov', b'x' * (20 * 1024 * 1024 + 1), content_type='video/quicktime')
        response = self.client.post(url, {'files': big_video})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'pesa más de 20 MB')
        self.assertEqual(artwork.files.count(), 3)

        artwork_file = artwork.files.get(name='plano.pdf')
        self.client.post(reverse('artwork_file_delete', args=[artwork.pk, artwork_file.pk]))
        self.assertEqual(artwork.files.count(), 2)

    def test_grant_page_and_main_form_never_blank_each_other(self):
        artwork = Artwork.objects.create(
            event=self.event, owner=self.owner, title='Faro', proposal='Una pata',
            grant_requested=True, grant_justification='Madera',
        )
        self.client.force_login(self.owner)
        response = self.client.post(reverse('artwork_edit', args=[artwork.pk]), {
            'title': 'Faro', 'proposal': 'Una pata gigante', 'expected_version': artwork.version, 'action': 'beca',
        })
        self.assertRedirects(response, reverse('artwork_grant', args=[artwork.pk]), fetch_redirect_response=False)
        artwork.refresh_from_db()
        self.assertEqual((artwork.proposal, artwork.grant_justification), ('Una pata gigante', 'Madera'))

        response = self.client.post(reverse('artwork_grant', args=[artwork.pk]), {
            'grant_requested': 'on', 'grant_justification': 'Madera y tela', 'grant_currency': 'ARS', 'expected_version': artwork.version,
        })
        self.assertRedirects(response, reverse('artwork_grant', args=[artwork.pk]), fetch_redirect_response=False)
        artwork.refresh_from_db()
        self.assertEqual((artwork.proposal, artwork.grant_justification), ('Una pata gigante', 'Madera y tela'))

    def test_step_status_counts_what_is_on_screen(self):
        # Instalación nueva: sin nombre no puede estar completa.
        self.open_registration()
        self.client.force_login(self.owner)
        response = self.client.get(reverse('artwork_create', args=[self.event.slug]))
        self.assertContains(response, 'Faltan 4 campos')
        self.assertNotContains(response, 'fa-circle-check" aria-hidden="true"></i>Completo</span>')

        # Lo guardado está completo, pero el nombre se borró y volvió con error.
        artwork = Artwork.objects.create(
            event=self.event, owner=self.owner, title='Faro', proposal='Una pata', dimensions='3 m', materials='Madera',
        )
        steps = self.steps_by_key(artwork)
        self.assertTrue(steps['detalles'].complete)
        response = self.client.post(reverse('artwork_edit', args=[artwork.pk]), {
            'title': '', 'proposal': 'Una pata', 'dimensions': '3 m', 'materials': 'Madera', 'expected_version': artwork.version,
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Falta 1 campo')
        self.assertContains(response, '<a href="#id_title">Nombre de la propuesta</a>', html=True)

    def test_errors_are_summarized_and_marked_on_the_field(self):
        artwork = Artwork.objects.create(event=self.event, owner=self.owner, title='Faro')
        self.client.force_login(self.owner)
        response = self.client.post(reverse('artwork_edit', args=[artwork.pk]), {
            'title': 'Faro', 'uses_fire': 'on', 'expected_version': artwork.version,
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'No se guardó. Revisá los campos marcados en rojo')
        self.assertContains(response, 'aria-invalid="true"')
        self.assertContains(response, 'id="id_fire_details-error"')

    def test_physical_copy_is_dated_when_estafa_receives_it(self):
        artwork = Artwork.objects.create(event=self.event, owner=self.owner, title='Faro')
        form = ArtworkReviewForm({
            'understanding_letter_physical_received': 'on', 'understanding_letter_physical_custodian': 'Juan Pérez',
            'grant_status': artwork.grant_status, 'benefit_status': artwork.benefit_status,
            'expected_updated_at': artwork.updated_at.isoformat(),
        }, instance=artwork)
        self.assertTrue(form.is_valid(), form.errors)
        artwork = form.save()
        self.assertEqual(artwork.understanding_letter_physical_received_at, timezone.localdate())
        self.client.force_login(self.owner)
        response = self.client.get(reverse('artwork_edit', args=[artwork.pk]))
        self.assertContains(response, 'ESTAFA recibió la copia física')
        self.assertContains(response, f"La recibió Juan Pérez el {timezone.localdate():%d/%m/%Y}.")

    def team_artwork(self):
        self.client.force_login(self.owner)
        self.program.registration_closes = timezone.now() + timedelta(days=1)
        self.program.save(update_fields=['registration_closes'])
        self.client.post(reverse('artwork_create', args=[self.event.slug]), {'title': 'Faro'})
        return Artwork.objects.get(owner=self.owner)

    def give_ticket(self, user):
        ticket_type = TicketType.objects.create(event=self.event, name='General', price=Decimal('10.00'), ticket_count=10)
        order = Order.objects.create(
            first_name='A', last_name='B', email=user.email, phone='1111111111', dni='30111222',
            amount=Decimal('10.00'), event=self.event, user=user, status=Order.OrderStatus.CONFIRMED,
        )
        return NewTicket.objects.create(event=self.event, order=order, ticket_type=ticket_type, owner=user, holder=user)

    @patch('art.views.send_mail')
    def test_team_early_entry_and_late_checkout_per_person(self, send_mail):
        artwork = self.team_artwork()
        self.client.post(reverse('artwork_team_add', args=[artwork.pk]), {'identifier': self.collaborator.email})
        group = artwork.operations_group
        group.ingreso_anticipado_amount, group.late_checkout_amount = 1, 1
        group.save(update_fields=['ingreso_anticipado_amount', 'late_checkout_amount'])
        leader = group.miembros.get(user=self.owner)
        collaborator = group.miembros.get(user=self.collaborator)
        url = reverse('artwork_team_benefits', args=[artwork.pk])
        day = (timezone.localtime(self.event.start) - timedelta(days=2)).date()

        # Cerrado hasta que ESTAFA lo habilita.
        self.assertEqual(self.client.post(url, {f'early_{leader.pk}': day}).status_code, 403)
        self.open_logistics()
        self.give_ticket(self.owner)
        page = self.client.get(reverse('artwork_edit', args=[artwork.pk]))
        self.assertContains(page, 'Quién entra antes y quién se queda después')
        self.assertContains(page, 'Necesita su bono', count=1)

        # Fuera de rango: error en el campo, nada guardado.
        response = self.client.post(url, {f'early_{leader.pk}': self.event.start.date() + timedelta(days=3)})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'cuando empieza el evento')
        leader.refresh_from_db()
        self.assertIsNone(leader.ingreso_anticipado_fecha)

        # Quien no tiene bono no se puede marcar, aunque se envíe.
        response = self.client.post(url, {
            f'early_{leader.pk}': day, f'late_{leader.pk}': 'on', f'late_{collaborator.pk}': 'on',
        })
        self.assertEqual(response.status_code, 302)
        leader.refresh_from_db()
        collaborator.refresh_from_db()
        self.assertEqual((leader.ingreso_anticipado_fecha, leader.ingreso_anticipado, leader.late_checkout), (day, True, True))
        self.assertFalse(collaborator.late_checkout)

        # Los cupos se respetan.
        self.give_ticket(self.collaborator)
        response = self.client.post(url, {f'early_{leader.pk}': day, f'early_{collaborator.pk}': day})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'cupos de ingreso anticipado')

    @patch('art.views.send_mail')
    def test_team_is_the_artwork_group_and_people_join_by_email_or_document(self, send_mail):
        artwork = self.team_artwork()
        self.assertEqual(artwork.operations_group.lider, self.owner)
        self.assertEqual(artwork.operations_group.tipo.nombre, 'ARTE')
        self.assertTrue(artwork.is_team_member(self.owner))

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(reverse('artwork_team_add', args=[artwork.pk]), {'identifier': '10.000.002'})
        self.assertEqual(response.url, f"{reverse('artwork_edit', args=[artwork.pk])}#equipo")
        self.assertTrue(artwork.is_team_member(self.collaborator))
        self.assertFalse(artwork.can_edit(self.collaborator))
        self.assertEqual(send_mail.call_args.kwargs['template_name'], 'art_team_member_added')
        self.assertEqual(send_mail.call_args.kwargs['recipient_list'], [self.collaborator.email])
        self.assertFalse(send_mail.call_args.kwargs['context']['can_edit'])
        self.assertFalse(send_mail.call_args.kwargs['context']['missing_ticket'])

        EmailAddress.objects.create(user=self.stranger, email='otra.cuenta@example.com', verified=True)
        self.client.post(reverse('artwork_team_add', args=[artwork.pk]), {'identifier': 'OTRA.cuenta@example.com'})
        self.assertTrue(artwork.is_team_member(self.stranger))

        duplicate = self.client.post(reverse('artwork_team_add', args=[artwork.pk]), {'identifier': self.collaborator.email})
        self.assertContains(duplicate, 'Esa persona ya es parte del equipo de la propuesta.')
        missing = self.client.post(reverse('artwork_team_add', args=[artwork.pk]), {'identifier': 'nadie@example.com'})
        self.assertContains(missing, 'No encontramos una cuenta con ese email o DNI.')
        self.assertContains(missing, 'aria-invalid="true"')
        self.assertEqual(artwork.team_members().count(), 3)

        self.client.force_login(self.stranger)
        self.assertContains(self.client.get(reverse('art_dashboard')), 'Faro')
        page = self.client.get(reverse('artwork_edit', args=[artwork.pk]))
        self.assertContains(page, 'Puede ver')
        self.assertContains(page, 'podés ver la propuesta. Para editarla, pedile permiso')
        self.assertNotContains(page, reverse('artwork_team_add', args=[artwork.pk]))
        self.assertTrue(page.context['form'].fields['title'].disabled)
        # Solo ver no es lo mismo que una sección cerrada: sin insignias, sin Guardar, sin cargas.
        self.assertNotContains(page, 'badge bg-secondary')
        self.assertNotContains(page, 'value="save"')
        self.assertNotContains(page, reverse('artwork_photo_upload', args=[artwork.pk]))
        self.assertNotContains(page, 'Agregar ítem')
        response = self.client.post(reverse('grant_item_create', args=[artwork.pk, 'budget']), {
            'item_type': 'materials', 'concept': 'Hierro', 'amount': '1500',
        })
        self.assertEqual(response.status_code, 403)
        self.assertFalse(artwork.grant_items.exists())

    def test_team_roles_limit_who_adds_removes_and_grants_editing(self):
        artwork = self.team_artwork()
        self.client.post(reverse('artwork_team_add', args=[artwork.pk]), {'identifier': self.collaborator.email})
        self.client.post(reverse('artwork_team_add', args=[artwork.pk]), {'identifier': self.stranger.email})
        editor = artwork.team_members().get(user=self.collaborator)
        viewer = artwork.team_members().get(user=self.stranger)
        leader = artwork.team_members().get(user=self.owner)

        self.client.force_login(self.stranger)
        extra = User.objects.create_user(username='extra', email='extra@example.com')
        self.assertEqual(self.client.post(reverse('artwork_team_add', args=[artwork.pk]), {'identifier': extra.email}).status_code, 403)
        self.assertEqual(self.client.post(reverse('artwork_team_access', args=[artwork.pk, viewer.pk]), {'can_edit': 'on'}).status_code, 403)

        self.client.force_login(self.owner)
        self.client.post(reverse('artwork_team_access', args=[artwork.pk, editor.pk]), {'can_edit': 'on'})
        self.assertTrue(artwork.can_edit(self.collaborator))
        self.assertEqual(self.client.post(reverse('artwork_team_remove', args=[artwork.pk, leader.pk])).status_code, 403)
        self.assertEqual(self.client.post(reverse('artwork_team_access', args=[artwork.pk, leader.pk])).status_code, 403)

        self.client.force_login(self.collaborator)
        self.assertEqual(self.client.post(reverse('artwork_team_add', args=[artwork.pk]), {'identifier': extra.email}).status_code, 302)
        self.assertEqual(self.client.post(reverse('artwork_team_access', args=[artwork.pk, viewer.pk]), {'can_edit': 'on'}).status_code, 403)
        page = self.client.get(reverse('artwork_edit', args=[artwork.pk]))
        self.assertNotContains(page, f'id="team-edit-{viewer.pk}"')
        self.assertEqual(self.client.post(reverse('artwork_team_remove', args=[artwork.pk, viewer.pk])).status_code, 302)
        self.assertFalse(artwork.is_team_member(self.stranger))

        self.client.force_login(self.admin)
        self.client.post(reverse('artwork_team_remove', args=[artwork.pk, editor.pk]))
        self.assertFalse(artwork.is_team_member(self.collaborator))
        self.assertFalse(artwork.can_edit(self.collaborator))

    def test_team_ticket_warning_follows_the_sale(self):
        artwork = self.team_artwork()
        self.client.post(reverse('artwork_team_add', args=[artwork.pk]), {'identifier': self.collaborator.email})
        url = reverse('artwork_edit', args=[artwork.pk])
        self.assertNotContains(self.client.get(url), 'class="team-ticket-warning"')

        # Venta planificada: avisa cuándo abre, sin link.
        opens = timezone.localtime() + timedelta(days=3)
        future = TicketType.objects.create(event=self.event, name='Futura', price=Decimal('10.00'), ticket_count=10, date_from=opens)
        page = self.client.get(url)
        self.assertContains(page, f"Todavía no tenés tu bono. La venta abre el {opens.day} de")
        self.assertContains(page, f"Todavía no tiene bono. La venta abre el {opens.day} de")
        self.assertNotContains(page, 'Conseguí tu bono')

        # Venta abierta.
        general = self.give_ticket(self.collaborator).ticket_type
        page = self.client.get(url)
        self.assertContains(page, 'Todavía no tenés tu bono para este evento')
        self.assertContains(page, reverse('event_home', args=[self.event.slug]))
        self.assertNotContains(page, 'Todavía no tiene bono')

        # Agotado: sólo queda la transferencia.
        future.delete()
        self.event.max_tickets = 1
        self.event.save(update_fields=['max_tickets'])
        order = Order.objects.create(
            first_name='A', last_name='B', email='x@example.com', phone='1111111111', dni='30111223',
            amount=Decimal('10.00'), event=self.event, status=Order.OrderStatus.CONFIRMED,
        )
        OrderTicket.objects.create(order=order, ticket_type=general, quantity=1)
        page = self.client.get(url)
        self.assertContains(page, 'Ya no quedan bonos a la venta. Para participar, pedile a alguien que te transfiera el suyo')
        self.assertNotContains(page, 'Conseguí tu bono')

        # Pasó la fecha de transferencias.
        self.event.transfers_enabled_until = timezone.now() - timedelta(days=1)
        self.event.save(update_fields=['transfers_enabled_until'])
        self.assertContains(self.client.get(url), 'No tenés bono para este evento, así que no vas a poder participar del equipo.')
        self.client.force_login(self.collaborator)
        self.assertContains(self.client.get(url), 'No tiene bono, así que no va a participar del equipo.')

    def test_joining_a_group_needs_no_ticket_but_early_entry_does(self):
        from events.models import GrupoMiembro

        artwork = self.team_artwork()
        member = GrupoMiembro.objects.create(grupo=artwork.operations_group, user=self.collaborator)
        member.ingreso_anticipado = True
        with self.assertRaisesMessage(ValidationError, 'Para tener ingreso anticipado o late checkout necesita uno.'):
            member.save()
        ticket = self.give_ticket(self.collaborator)
        member.save()
        member.late_checkout = True
        member.save()

        # Desvincular el bono saca los beneficios, pero la persona sigue en el equipo.
        self.complete_profile(self.collaborator)
        self.client.force_login(self.collaborator)
        self.client.post(reverse('unassign_ticket', args=[ticket.key]))
        member.refresh_from_db()
        self.assertFalse(member.ingreso_anticipado or member.late_checkout)
        self.assertTrue(artwork.is_team_member(self.collaborator))

    def test_public_description_limit_is_configurable(self):
        self.program.public_description_max_length = 10
        self.program.save(update_fields=['public_description_max_length'])
        form = self.artwork_form({'title': 'Faro', 'public_description': '12345678901'})
        self.assertFalse(form.is_valid())
        self.assertIn('public_description', form.errors)

        existing = Artwork.objects.create(
            event=self.event, owner=self.owner, title='Existente', public_description='12345678901',
        )
        unchanged = self.artwork_form({
            'title': 'Existente editada', 'public_description': existing.public_description,
            'expected_version': existing.version,
        }, artwork=existing)
        self.assertTrue(unchanged.is_valid(), unchanged.errors)

    def test_public_description_counts_line_breaks_like_the_browser(self):
        # El navegador cuenta cada salto como 1 carácter pero lo envía como \r\n.
        description = '\r\n'.join(['x' * 50, 'x' * 50, 'x' * 50, 'x' * 47])
        artwork = Artwork.objects.create(event=self.event, owner=self.owner, title='Desbio')
        form = self.artwork_form(
            {'title': 'Desbio', 'public_description': description, 'expected_version': artwork.version}, artwork=artwork,
        )
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data['public_description'], description.replace('\r\n', '\n'))
        self.assertEqual(len(form.cleaned_data['public_description']), 200)

    def test_planned_registration_is_closed(self):
        self.client.force_login(self.owner)
        url = reverse('artwork_create', args=[self.event.slug])
        self.assertRedirects(self.client.get(url), reverse('art_dashboard'))
        response = self.client.post(url, {'title': 'Faro'})
        self.assertRedirects(response, reverse('art_dashboard'))
        self.assertFalse(Artwork.objects.filter(owner=self.owner).exists())

    def test_stale_collaborator_update_is_rejected(self):
        artwork = Artwork.objects.create(event=self.event, owner=self.owner, title='Original', proposal='Texto')
        artwork.collaborators.add(self.collaborator)
        owner_form = self.artwork_form({
            'kind': Artwork.Kind.POPUP, 'title': 'Primero', 'proposal': 'Texto', 'expected_version': 1,
        }, artwork=artwork)
        self.assertTrue(owner_form.is_valid(), owner_form.errors)
        owner_form.save()

        stale = self.artwork_form({
            'kind': Artwork.Kind.POPUP, 'title': 'Pisa cambios', 'proposal': 'Texto', 'expected_version': 1,
        }, artwork=artwork, actor=self.collaborator)
        self.assertFalse(stale.is_valid())
        self.assertIn('Otra persona guardó', str(stale.non_field_errors()))

    def test_grant_items_and_request_use_the_grant_currency(self):
        artwork = Artwork.objects.create(event=self.event, owner=self.owner, grant_currency='USD')

        def item_form(data, instance=None):
            return ArtworkGrantItemForm(
                data, instance=instance or ArtworkGrantItem(artwork=artwork, created_by=self.owner),
                phase=ArtworkGrantItem.Phase.BUDGET,
            )

        blank = item_form(None)
        self.assertTrue(blank.fields['images'].widget.allow_multiple_selected)
        self.assertTrue(ArtworkPhotoUploadForm().fields['images'].widget.allow_multiple_selected)
        # El ítem sólo lleva un monto, en la moneda de la beca.
        self.assertEqual(blank.fields['amount'].label, 'Monto')
        self.assertFalse({'currency', 'exchange_rate', 'rate_date', 'rate_source'} & set(blank.fields))
        # El presupuesto admite mano de obra y proveedores; la rendición, sólo lo que cubre la beca.
        self.assertEqual(
            [value for value, _ in blank.fields['item_type'].choices], ['materials', 'equipment', 'labor', 'service'],
        )
        self.assertTrue(item_form({'item_type': 'labor', 'concept': 'Soldador', 'amount': '10'}).is_valid())
        expense = ArtworkGrantItemForm(
            {'item_type': 'labor', 'concept': 'Soldador', 'amount': '10'},
            instance=ArtworkGrantItem(artwork=artwork, phase='expense'), phase='expense',
        )
        self.assertEqual([value for value, _ in expense.fields['item_type'].choices], ['materials', 'equipment'])
        self.assertFalse(expense.is_valid())

        localized = item_form({'item_type': 'materials', 'concept': 'Placa', 'amount': '150,50'})
        self.assertTrue(localized.is_valid(), localized.errors)
        placa = localized.save()
        self.assertEqual(placa.amount, Decimal('150.50'))

        # La confirmación extra depende de la moneda: USD 1.000 o ARS 1.000.000.
        large = item_form({'item_type': 'equipment', 'concept': 'Equipo', 'amount': '1.000,00'})
        self.assertFalse(large.is_valid())
        self.assertIn('confirm_large_amount', large.errors)
        confirmed = item_form({'item_type': 'equipment', 'concept': 'Equipo', 'amount': '1.000,00', 'confirm_large_amount': 'on'})
        self.assertTrue(confirmed.is_valid(), confirmed.errors)
        confirmed.save()
        self.assertEqual(artwork.budget_total, Decimal('1150.50'))

        previous_update = placa.updated_at.isoformat()
        ArtworkGrantItem.objects.filter(pk=placa.pk).update(amount=20, updated_at=timezone.now())
        placa.refresh_from_db()
        stale = item_form({
            'item_type': placa.item_type, 'concept': placa.concept, 'amount': '30', 'expected_updated_at': previous_update,
        }, instance=placa)
        self.assertFalse(stale.is_valid())

        # Mano de obra entra al presupuesto, pero la beca no la cubre ni cuenta para lo que se puede pedir.
        ArtworkGrantItem.objects.create(
            artwork=artwork, phase='budget', item_type='labor', concept='Soldador', amount=500, created_by=self.owner,
        )
        self.assertEqual((artwork.budget_total, artwork.fundable_budget_total), (Decimal('1520.00'), Decimal('1020.00')))

        self.client.force_login(self.owner)
        grant_url = reverse('artwork_grant', args=[artwork.pk])
        page = self.client.get(grant_url)
        self.assertContains(page, 'USD 1.520,00')
        self.assertContains(page, 'Cubre la beca')
        self.assertContains(page, 'USD 1.020,00')
        self.assertContains(page, 'No lo cubre la beca', count=1)
        self.assertContains(page, 'Beca · Incompleta')
        self.assertContains(page, 'todavía no está presentada')
        self.assertNotContains(page, 'Presentar solicitud de beca')

        def save(**data):
            return self.client.post(grant_url, {
                'grant_justification': 'Necesitamos apoyo para producir la obra.',
                'grant_currency': 'USD', 'grant_requested_amount': '800', 'grant_payee_name': 'Ana Artista',
                'grant_payee_tax_id': '20-12345678-6', 'grant_payee_account': 'ana.artista.mp',
                'grant_terms_accepted': 'on', 'expected_version': Artwork.objects.get(pk=artwork.pk).version, **data,
            })

        # CUIT con verificador incorrecto, CBU corto y alias con caracteres de más.
        self.assertContains(save(grant_payee_tax_id='20-12345678-9'), 'Ese CUIT o CUIL no es válido')
        self.assertContains(save(grant_payee_tax_id='20-1234567'), 'El CUIT o CUIL tiene 11 números')
        self.assertContains(save(grant_payee_account='12345'), 'El CBU o CVU tiene 22 dígitos.')
        self.assertContains(save(grant_payee_account='alias con espacios y ñ'), 'Ingresá un CBU o CVU')
        artwork.refresh_from_db()
        self.assertEqual(artwork.grant_payee_tax_id, '')

        # Sin aceptar las condiciones, o pidiendo más que el presupuesto, guarda pero no queda presentada.
        response = save(grant_terms_accepted='', grant_requested_amount='2.000,00')
        self.assertRedirects(response, grant_url, fetch_redirect_response=False)
        page = self.client.get(grant_url)
        self.assertContains(page, 'alert alert-warning grant-pending', count=2)
        self.assertContains(page, 'El monto que pedís no puede superar el presupuesto de materiales y equipamiento (USD 1.020,00).')
        self.assertContains(page, 'Aceptá las condiciones de la beca.')
        artwork.refresh_from_db()
        self.assertEqual((artwork.grant_status, artwork.grant_requested), (Artwork.GrantStatus.NOT_REQUESTED, False))
        self.assertIsNone(artwork.grant_terms_accepted_at)

        # Con el tope del programa, el pedido no puede pasar ese porcentaje del presupuesto.
        ArtProgram.objects.filter(pk=self.program.pk).update(grant_max_percent=70)
        save()
        page = self.client.get(grant_url)
        self.assertContains(page, 'El monto que pedís no puede superar el 70 % del presupuesto de materiales y equipamiento (USD 714,00).')
        self.assertContains(page, 'No puede superar el 70 % del presupuesto de materiales y equipamiento.')
        ArtProgram.objects.filter(pk=self.program.pk).update(grant_max_percent=None)

        # Guardar con todo completo es presentar: no hay un paso aparte.
        with patch('art.views.send_grant_application_email') as notify, self.captureOnCommitCallbacks(execute=True):
            response = save(grant_payee_account='0000003100012345678901')
            self.assertRedirects(response, grant_url, fetch_redirect_response=False)
        notify.assert_called_once()
        artwork.refresh_from_db()
        self.assertEqual(
            (artwork.grant_payee_tax_id, artwork.grant_payee_account, artwork.grant_requested_amount, artwork.grant_terms_accepted_by),
            ('20123456786', '0000003100012345678901', Decimal('800'), self.owner),
        )
        self.assertIsNotNone(artwork.grant_terms_accepted_at)
        self.assertEqual((artwork.grant_status, artwork.grant_requested), (Artwork.GrantStatus.PENDING, True))
        self.assertIsNotNone(artwork.grant_submitted_at)
        page = self.client.get(grant_url)
        self.assertContains(page, 'alert alert-success grant-presented', count=2)
        self.assertNotContains(page, 'todavía no está presentada')
        self.assertNotContains(page, 'Presentar solicitud de beca')

        # Presentada, se sigue editando hasta que se apruebe, sin volver a avisarle a Becas.
        with patch('art.views.send_grant_application_email') as notify, self.captureOnCommitCallbacks(execute=True):
            save(grant_payee_name='Otra persona', grant_payee_account='0000003100012345678901')
        notify.assert_not_called()
        artwork.refresh_from_db()
        self.assertEqual((artwork.grant_payee_name, artwork.grant_status), ('Otra persona', Artwork.GrantStatus.PENDING))

        # Si queda incompleta, deja de estar presentada; al completarla vuelve, sin otro aviso.
        response = self.client.post(reverse('grant_item_delete', args=[artwork.pk, placa.pk]), follow=True)
        self.assertEqual(Artwork.objects.get(pk=artwork.pk).grant_status, Artwork.GrantStatus.PENDING)
        response = save(grant_terms_accepted='', grant_payee_account='0000003100012345678901')
        artwork.refresh_from_db()
        self.assertEqual((artwork.grant_status, artwork.grant_requested), (Artwork.GrantStatus.NOT_REQUESTED, False))
        self.assertContains(self.client.get(grant_url), 'dejó de estar presentada')
        with patch('art.views.send_grant_application_email') as notify, self.captureOnCommitCallbacks(execute=True):
            save(grant_payee_account='0000003100012345678901')
        notify.assert_not_called()
        artwork.refresh_from_db()
        self.assertEqual(artwork.grant_status, Artwork.GrantStatus.PENDING)

        # Aprobada, el equipo ya no la modifica.
        Artwork.objects.filter(pk=artwork.pk).update(grant_status=Artwork.GrantStatus.APPROVED)
        save(grant_currency='ARS', grant_payee_name='Tercera persona', grant_payee_account='0000003100012345678901')
        artwork.refresh_from_db()
        self.assertEqual((artwork.grant_currency, artwork.grant_payee_name), ('USD', 'Ana Artista'))
        response = self.client.post(reverse('grant_item_create', args=[artwork.pk, 'budget']), {
            'item_type': 'materials', 'concept': 'Tornillos', 'amount': '5',
        })
        self.assertEqual(response.status_code, 403)

    def test_grant_page_intro_links_the_rules_and_shows_the_deadline(self):
        artwork = Artwork.objects.create(event=self.event, owner=self.owner, title='Faro')
        self.client.force_login(self.owner)
        grant_url = reverse('artwork_grant', args=[artwork.pk])
        page = self.client.get(grant_url)
        self.assertContains(page, f'El Programa de Becas {self.event.name} ofrece apoyo económico')
        self.assertNotContains(page, 'target="_blank" rel="noopener">Reglamento de Becas</a>')
        program = self.event.art_program
        program.grant_rules_url = 'https://example.com/reglamento'
        program.grant_deadline = timezone.make_aware(datetime(2030, 12, 15, 12))
        program.save()
        page = self.client.get(grant_url)
        self.assertContains(page, '<a href="https://example.com/reglamento" target="_blank" rel="noopener">Reglamento de Becas</a>')
        self.assertContains(page, 'descriptas en el <a href="https://example.com/reglamento" target="_blank" rel="noopener">reglamento</a>')
        self.assertContains(page, 'La fecha límite para enviar la solicitud es el 15 de diciembre de 2030.')

    def test_save_bar_makes_room_for_chat_bubble(self):
        artwork = Artwork.objects.create(event=self.event, owner=self.owner, title='Faro')
        self.client.force_login(self.owner)
        page = self.client.get(reverse('artwork_edit', args=[artwork.pk]))
        self.assertContains(page, 'class="save-bar', count=1)
        self.assertContains(page, 'data-sticky-actions>', count=1)
        self.assertContains(page, '[data-sticky-actions].chat-bubble-room')

    def test_permissions_team_and_multiple_photo_upload(self):
        artwork = Artwork.objects.create(event=self.event, owner=self.owner, title='Faro', proposal='Texto')
        self.client.force_login(self.stranger)
        self.assertEqual(self.client.get(reverse('artwork_edit', args=[artwork.pk])).status_code, 404)

        artwork.collaborators.add(self.collaborator, self.admin)
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get(reverse('artwork_edit', args=[artwork.pk])).status_code, 200)

        invited = self.complete_profile(User.objects.create_user(username='invitada', email='invitada@example.com'))
        response = self.client.post(reverse('artwork_team_add', args=[artwork.pk]), {'identifier': 'Invitada@Example.com'})
        self.assertEqual(response.status_code, 302)
        artwork.refresh_from_db()
        self.assertTrue(artwork.is_team_member(invited))
        self.assertFalse(artwork.can_edit(invited))
        self.client.force_login(invited)
        self.assertEqual(self.client.get(reverse('artwork_edit', args=[artwork.pk])).status_code, 200)
        self.client.force_login(self.owner)
        member = artwork.team_members().get(user=invited)
        self.client.post(reverse('artwork_team_access', args=[artwork.pk, member.pk]), {'can_edit': 'on'})
        self.assertTrue(artwork.can_edit(invited))
        self.client.force_login(invited)

        self.program.gallery_opens = timezone.now() - timedelta(hours=1)
        self.program.save(update_fields=['gallery_opens'])
        image = self.image('obra.gif')
        response = self.client.post(reverse('artwork_photo_upload', args=[artwork.pk]), {
            'stage': ArtworkPhoto.Stage.PROCESS,
            'caption': 'En construcción',
            'images': image,
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(artwork.photos.count(), 1)

        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(reverse('art_admin_dashboard', args=[self.event.slug])).status_code, 200)
        self.assertEqual(self.client.get(reverse('artwork_review', args=[self.event.slug, artwork.pk])).status_code, 200)

        self.assertFalse(ArtworkPhotoUploadForm({'stage': ArtworkPhoto.Stage.PROCESS}, {}).is_valid())

    def test_people_show_by_nickname_then_full_name_then_email(self):
        from art.templatetags.art_format import person_full_name, person_label, person_name

        user = User.objects.create_user(username='sin-nombre', email='sin@example.com')
        self.assertEqual((person_name(user), person_full_name(user), person_label(user)), ('sin@example.com', '', 'sin@example.com'))
        user.first_name, user.last_name = 'Juan Bautista', 'Sanchez'
        self.assertEqual((person_name(user), person_full_name(user)), ('Juan Bautista Sanchez', ''))
        user.profile.nickname = 'Juancho'
        self.assertEqual(person_name(user), 'Juancho')
        self.assertEqual(person_label(user), 'Juancho (Juan Bautista Sanchez)')
        self.assertEqual(person_name(None), '')

    def test_admin_list_shows_people_by_name_and_searches_them(self):
        self.owner.first_name, self.owner.last_name = 'Ana', 'Artista'
        self.owner.save()
        self.owner.profile.nickname = 'Anita'
        self.owner.profile.save()
        Artwork.objects.create(event=self.event, owner=self.owner, title='Faro')
        self.client.force_login(self.admin)
        url = reverse('art_admin_dashboard', args=[self.event.slug])
        dashboard = self.client.get(url)
        self.assertContains(dashboard, 'Anita')
        # El email sólo aparece en la columna de contactos (oculta hasta que ESTAFA la activa).
        self.assertContains(dashboard, self.owner.email, count=2)
        self.assertContains(dashboard, f'href="mailto:{self.owner.email}"')
        self.assertNotContains(dashboard, 'No solicitada')
        self.assertNotContains(dashboard, '<th>Beca</th>', html=True)
        for query in ('anita', 'artista', self.owner.email):
            self.assertEqual([a.title for a in self.client.get(url, {'q': query}).context['artworks']], ['Faro'], query)

    def test_review_sections_mark_complete_when_required_fields_are_filled(self):
        from art.review_sections import COMPLETE, MISSING, UPCOMING, review_sections

        artwork = Artwork.objects.create(event=self.event, owner=self.owner, title='Faro')

        def section(key):
            return {item.key: item for item in review_sections(artwork, self.program)}[key]

        self.assertEqual(section('detalles').status, MISSING)
        self.assertEqual(section('detalles').missing, ['Descripción', 'Dimensiones', 'Materiales'])
        artwork.proposal, artwork.dimensions, artwork.materials = 'Una torre', '3 × 3', 'Madera'
        self.assertEqual(section('detalles').status, COMPLETE)
        artwork.uses_fire = True
        self.assertIn('Plan de extinción', section('detalles').missing)

        self.assertEqual(section('declaracion').missing, ['Responsabilidad sobre daños a terceros', 'Declaración digital', 'Declaración física'])
        artwork.understanding_letter_physical_waiver = True
        self.assertEqual(section('declaracion').missing, ['Responsabilidad sobre daños a terceros', 'Declaración digital'])

        self.assertEqual(section('checkout').status, UPCOMING)
        artwork.status = Artwork.Status.CHECKOUT_VERIFIED
        self.assertEqual((section('checkout').status, section('checkout').summary), (COMPLETE, 'Verificado'))
        # El orden de la línea de tiempo del equipo; el check-in va antes del checkout.
        self.assertEqual([item.key for item in review_sections(artwork, self.program)], [
            'detalles', 'equipo', 'desplegable', 'declaracion', 'ingreso', 'late-checkout', 'proveedores',
            'checkin', 'checkout', 'galeria',
        ])

    def test_review_page_shows_the_team_content_and_saves_estafa_fields(self):
        artwork = Artwork.objects.create(
            event=self.event, owner=self.owner, title='Faro', proposal='Una torre de luz', dimensions='3 × 3',
        )
        self.client.force_login(self.admin)
        url = reverse('artwork_review', args=[self.event.slug, artwork.pk])
        page = self.client.get(url)
        self.assertContains(page, 'Una torre de luz')
        self.assertContains(page, 'Pendiente: materiales')
        self.assertContains(page, 'form="estafa-review"')
        self.assertNotContains(page, reverse('artwork_photo_upload', args=[artwork.pk]))

        response = self.client.post(url, {
            'expected_updated_at': artwork.updated_at.isoformat(), 'checkout_staff_notes': 'Quedaron clavos',
            'assigned_location': 'Playa norte', 'benefit_status': artwork.benefit_status,
        })
        self.assertRedirects(response, url)
        artwork.refresh_from_db()
        self.assertEqual(artwork.checkout_staff_notes, 'Quedaron clavos')
        # La ubicación asignada ya no se carga desde acá.
        self.assertEqual(artwork.assigned_location, '')
        self.assertContains(self.client.get(url), 'Quedaron clavos')

    @patch('art.views.send_mail')
    def test_review_page_reads_the_team_summaries(self, send_mail):
        artwork = self.team_artwork()
        Artwork.objects.filter(pk=artwork.pk).update(
            burns=True, burn_preferred_time='Sábado a la noche', burn_company=Artwork.BurnCompany.ALONE,
            files_url='https://example.com/carpeta', arrival_date=date(2031, 3, 7), departure_date=date(2031, 3, 19),
            assigned_location='Playa norte',
        )
        artwork.files.create(file=self.image('boceto.gif'), name='boceto.gif')
        early_day = (timezone.localtime(self.event.start) - timedelta(days=2)).date()
        artwork.operations_group.miembros.filter(user=self.owner).update(ingreso_anticipado_fecha=early_day)
        self.client.force_login(self.admin)
        page = self.client.get(reverse('artwork_review', args=[self.event.slug, artwork.pk]))
        for text in (
            '<dt>Nombre</dt>\n<dd>Faro</dd>', 'Sábado a la noche', 'Sola', 'href="https://example.com/carpeta"', 'boceto.gif',
            f'Ingreso anticipado: {early_day:%d/%m/%Y}', 'No subida', 'name="checkout_staff_notes"',
            'name="understanding_letter_physical_waiver"',
        ):
            self.assertContains(page, text, html=False)
        # Nada de lo que ya no carga nadie ni de lo que ESTAFA no edita desde acá.
        for text in (
            '07/03/2031', '19/03/2031', 'Playa norte', 'Ubicación asignada', 'name="assigned_location"',
            'name="placement_notes"', 'name="understanding_letter"',
        ):
            self.assertNotContains(page, text, html=False)
        # Los resúmenes usan títulos h4 dentro de cada sección.
        self.assertContains(page, '<h4 class="summary-group-title">La idea</h4>', html=True)

    def test_event_admin_edits_the_art_program_by_step(self):
        from django.contrib import admin as django_admin
        from django.test import RequestFactory

        from art.admin import ArtProgramInline

        superuser = User.objects.create_superuser(username='root', email='root@example.com', password='x')
        self.client.force_login(superuser)
        page = self.client.get(reverse('admin:events_event_change', args=[self.event.pk]))
        for title in ('Inscripción', 'Detalles', 'Folleto y placement', 'Declaración de entendimiento',
                      'Logística', 'Galería y checkout', 'Becas', 'Recordatorios'):
            self.assertContains(page, f'<h2>{title}</h2>', html=True)
        self.assertContains(page, 'Puede ser posterior al cierre de inscripción')
        self.assertContains(page, 'Logística es el ingreso anticipado, el late checkout y los proveedores.')
        self.assertNotContains(page, 'Apertura de declaración')
        program_page = self.client.get(reverse('admin:art_artprogram_change', args=[self.program.pk]))
        self.assertContains(program_page, 'Apertura de becas')

        # Sin tocar el bloque, guardar un evento no crea un programa.
        other = Event.objects.create(
            name='Otro', slug='otro', start=self.event.start, end=self.event.end,
            transfers_enabled_until=self.event.transfers_enabled_until,
            header_image='events/heros/no-image.jpg', title='Otro', description='Evento',
        )
        request = RequestFactory().get('/')
        request.user = superuser
        formset_class = ArtProgramInline(Event, django_admin.site).get_formset(request, other)
        blank = formset_class(instance=other)
        data = {f'{blank.prefix}-{key}': value for key, value in (
            ('TOTAL_FORMS', '1'), ('INITIAL_FORMS', '0'), ('MIN_NUM_FORMS', '0'), ('MAX_NUM_FORMS', '1'),
        )}
        for name, field in blank.forms[0].fields.items():
            value = blank.forms[0].get_initial_for_field(field, name)
            if value is True:
                data[f'{blank.prefix}-0-{name}'] = 'on'
            elif value is not None and value is not False:
                data[f'{blank.prefix}-0-{name}'] = field.prepare_value(value)
            if field.show_hidden_initial:
                # El navegador devuelve el valor inicial oculto de los campos con default calculado.
                data[f'initial-{blank.prefix}-0-{name}'] = field.prepare_value(value)
        formset = formset_class(data, instance=other)
        self.assertTrue(formset.is_valid(), formset.errors)
        formset.save()
        self.assertFalse(ArtProgram.objects.filter(event=other).exists())

    def test_grants_wait_for_their_opening(self):
        self.assertEqual(self.program.checkpoint_state('grant'), 'open')
        self.program.grant_opens = timezone.now() + timedelta(days=1)
        self.assertEqual(self.program.checkpoint_state('grant'), 'upcoming')
        self.program.grant_opens = None
        self.assertEqual(self.program.checkpoint_state('grant'), 'upcoming')

    def test_empty_openings_are_not_enabled_and_empty_closings_never_close(self):
        program = ArtProgram(event=self.event)
        for block in ('registration', 'grant', 'logistics', 'gallery', 'checkout'):
            self.assertEqual(program.checkpoint_state(block), 'upcoming', block)
        for block in ('proposal', 'guide', 'understanding_letter_digital', 'understanding_letter_physical', 'grant_report'):
            self.assertEqual(program.checkpoint_state(block), 'open', block)
        self.assertFalse(program.registration_is_open())
        self.assertFalse(program.checkout_is_open())

    def test_program_closings_cannot_come_before_their_openings(self):
        now = timezone.now()
        program = ArtProgram(event=self.event)
        for opens, closes in ArtProgram.DATE_PAIRS:
            setattr(program, opens, now)
            setattr(program, closes, now - timedelta(days=1))
        with self.assertRaises(ValidationError) as raised:
            program.clean()
        self.assertEqual(set(raised.exception.message_dict), {closes for _, closes in ArtProgram.DATE_PAIRS})

    def test_current_program_works_before_its_event_is_active(self):
        self.open_registration()
        self.event.active = False
        self.event.save(update_fields=['active'])
        self.client.force_login(self.owner)
        dashboard = self.client.get(reverse('art_dashboard'))
        self.assertContains(dashboard, reverse('artwork_create', args=[self.event.slug]))
        self.assertNotContains(dashboard, 'Todavía no hay una convocatoria de Arte activa.')
        response = self.client.post(reverse('artwork_create', args=[self.event.slug]), {'title': 'Faro'})
        artwork = Artwork.objects.get(owner=self.owner)
        self.assertRedirects(response, reverse('artwork_edit', args=[artwork.pk]))

        self.program.is_current = False
        self.program.save(update_fields=['is_current'])
        self.assertContains(self.client.get(reverse('art_dashboard')), 'Todavía no hay una convocatoria de Arte activa.')
        self.assertEqual(self.client.get(reverse('artwork_create', args=[self.event.slug])).status_code, 404)

    def test_dashboard_says_when_registration_opens(self):
        self.client.force_login(self.owner)
        self.assertContains(self.client.get(reverse('art_dashboard')), 'La inscripción de propuestas de Arte cerró.')
        self.program.registration_opens = timezone.now() + timedelta(days=3)
        self.program.registration_closes = None
        self.program.save(update_fields=['registration_opens', 'registration_closes'])
        opens = timezone.localtime(self.program.registration_opens)
        self.assertContains(self.client.get(reverse('art_dashboard')), f'La inscripción abre el {opens:%d/%m/%Y %H:%M}.')
        self.program.registration_opens = None
        self.program.save(update_fields=['registration_opens'])
        self.assertContains(self.client.get(reverse('art_dashboard')), 'La inscripción todavía no abrió.')

    def test_dashboard_lists_estafa_members_to_contact(self):
        self.client.force_login(self.owner)
        page = self.client.get(reverse('art_dashboard'))
        # Sin apodo ni nombre no se muestra: los emails no se publican.
        self.assertNotContains(page, self.admin.email)
        self.admin.first_name, self.admin.last_name = 'Coordi', 'Nadora'
        self.admin.save(update_fields=['first_name', 'last_name'])
        page = self.client.get(reverse('art_dashboard'))
        self.assertContains(page, 'ESTAFA es el Equipo de Servicios y Tareas de Arte Fuego Austral: Coordi Nadora.')
        self.assertNotContains(page, self.admin.email)
        self.assertContains(page, 'Chateá con nosotros')

    def test_admin_dashboard_filters_and_exports_by_estafa_contact(self):
        contact = User.objects.create_user(
            username='juana', email='juana@example.com', first_name='Juana', last_name='Coord',
        )
        TeamMembership.objects.create(team=Team.objects.get(slug=ESTAFA_SLUG), user=contact, started_on=timezone.localdate())
        Artwork.objects.create(event=self.event, owner=self.owner, title='De Juana', estafa_contact=contact)
        Artwork.objects.create(event=self.event, owner=self.owner, title='Mía', estafa_contact=self.admin)
        Artwork.objects.create(event=self.event, owner=self.owner, title='Sin nadie')
        self.client.force_login(self.admin)
        url = reverse('art_admin_dashboard', args=[self.event.slug])

        def titles(contact_filter):
            return [artwork.title for artwork in self.client.get(url, {'contact': contact_filter}).context['artworks']]

        self.assertEqual(titles('all'), ['De Juana', 'Mía', 'Sin nadie'])
        self.assertEqual(titles(''), ['Mía'])  # sin elegir contacto: las propias
        self.assertEqual(titles('me'), ['Mía'])
        self.assertEqual(titles('none'), ['Sin nadie'])
        self.assertEqual(titles(str(contact.pk)), ['De Juana'])
        dashboard = self.client.get(url)
        self.assertIn((str(contact.pk), 'Juana Coord', 1), dashboard.context['contact_choices'])
        self.assertNotContains(dashboard, 'Etiquetas')
        self.assertNotContains(dashboard, 'Modalidad')

        exported = self.client.get(reverse('art_admin_export', args=[self.event.slug]), {
            'contact': contact.pk,
        }).content.decode('utf-8-sig')
        self.assertIn('Contacto de ESTAFA', exported)
        self.assertIn('Declaración de entendimiento digital', exported)
        self.assertIn('juana@example.com', exported)
        self.assertNotIn('Sin nadie', exported)
        self.assertNotIn('Etiquetas', exported)

    def test_structured_logistics_checkout_and_grant_item_images(self):
        artwork = Artwork.objects.create(
            event=self.event, owner=self.owner, title='Faro', proposal='Texto', grant_requested=True,
            status=Artwork.Status.ACTIVE,
        )
        self.program.checkout_opens = timezone.now() - timedelta(hours=1)
        self.program.save(update_fields=['checkout_opens'])
        self.open_logistics()
        self.client.force_login(self.owner)
        entry_at = timezone.localtime().replace(hour=9, minute=30, second=0, microsecond=0)
        early_exit_at = entry_at + timedelta(hours=8, minutes=30)
        dismantling_entry_at = entry_at + timedelta(days=4)
        dismantling_exit_at = dismantling_entry_at + timedelta(hours=9)

        response = self.client.post(reverse('artwork_team_add', args=[artwork.pk]), {'identifier': self.collaborator.email})
        self.assertEqual(response.status_code, 302)

        invalid_provider = self.client.post(reverse('artwork_provider_create', args=[artwork.pk]), {
            'company_name': 'Sin operación', 'contact_first_name': 'Luz', 'contact_last_name': 'Ríos',
            'email': 'sin-operacion@example.com', 'phone': '+5491199999999',
            'service_description': 'Traslado de estructura',
        })
        self.assertEqual(invalid_provider.status_code, 200)
        self.assertContains(invalid_provider, 'Elegí si el proveedor participa del ingreso')
        self.assertEqual(ArtworkProvider.objects.filter(artwork=artwork).count(), 0)

        incomplete_window = ArtworkProviderForm({
            'company_name': 'Ventana incompleta', 'contact_first_name': 'Luz', 'contact_last_name': 'Ríos',
            'email': 'ventana@example.com', 'phone': '+5491199999999',
            'service_description': 'Entrega', 'for_entry': 'on',
            'early_entry_at': entry_at.strftime('%Y-%m-%dT%H:%M'),
        })
        self.assertFalse(incomplete_window.is_valid())
        self.assertIn('early_exit_at', incomplete_window.errors)

        inverted_windows = ArtworkProviderForm({
            'company_name': 'Ventanas invertidas', 'contact_first_name': 'Luz', 'contact_last_name': 'Ríos',
            'email': 'invertidas@example.com', 'phone': '+5491199999999',
            'service_description': 'Entrega y retiro', 'for_entry': 'on', 'for_exit': 'on',
            'early_entry_at': entry_at.strftime('%Y-%m-%dT%H:%M'),
            'early_exit_at': (entry_at + timedelta(days=3)).strftime('%Y-%m-%dT%H:%M'),
            'dismantling_entry_at': (entry_at + timedelta(days=2)).strftime('%Y-%m-%dT%H:%M'),
            'dismantling_exit_at': (entry_at + timedelta(days=4)).strftime('%Y-%m-%dT%H:%M'),
        })
        self.assertFalse(inverted_windows.is_valid())
        self.assertIn('dismantling_entry_at', inverted_windows.errors)

        response = self.client.post(reverse('artwork_provider_create', args=[artwork.pk]), {
            'company_name': 'Grúas Sur', 'contact_first_name': 'Luz', 'contact_last_name': 'Ríos',
            'email': 'logistica@example.com', 'phone': '+5491199999999',
            'service_description': 'Traslado de estructura', 'for_entry': 'on', 'for_exit': 'on',
            'early_entry_at': entry_at.strftime('%Y-%m-%dT%H:%M'),
            'early_exit_at': early_exit_at.strftime('%Y-%m-%dT%H:%M'),
            'dismantling_entry_at': dismantling_entry_at.strftime('%Y-%m-%dT%H:%M'),
            'dismantling_exit_at': dismantling_exit_at.strftime('%Y-%m-%dT%H:%M'),
        })
        self.assertEqual(response.status_code, 302)
        provider = ArtworkProvider.objects.get(artwork=artwork)
        self.assertEqual(timezone.localtime(provider.early_entry_at).strftime('%H:%M'), '09:30')
        self.assertEqual(timezone.localtime(provider.early_exit_at).strftime('%H:%M'), '18:00')
        self.assertEqual(timezone.localtime(provider.dismantling_entry_at).strftime('%H:%M'), '09:30')
        self.assertEqual(timezone.localtime(provider.dismantling_exit_at).strftime('%H:%M'), '18:30')
        page = self.client.get(reverse('artwork_edit', args=[artwork.pk]))
        self.assertIn(provider, page.context['entry_providers'])
        self.assertIn(provider, page.context['exit_providers'])
        self.assertContains(page, reverse('artwork_provider_edit', args=[artwork.pk, provider.pk]))
        self.assertContains(page, 'Ingreso anticipado')
        self.assertContains(page, 'Desarme y retiro')
        self.assertContains(page, "const key = 'art-position';")
        with self.assertRaises(IntegrityError), transaction.atomic():
            ArtworkProvider.objects.create(
                artwork=artwork, company_name='Inválido', contact_first_name='Sin', contact_last_name='Operación',
                email='invalido@example.com', phone='+5491100000000', service_description='Ninguna',
                for_entry=False, for_exit=False,
            )
        response = self.client.post(reverse('artwork_vehicle_create', args=[artwork.pk, provider.pk]), {
            'vehicle_type': 'truck', 'plate': 'ab 123 cd', 'make_model': 'Iveco Daily',
            'driver_name': 'Luz Ríos', 'driver_document_type': 'DNI',
            'driver_document_number': '28999111', 'notes': 'Caja abierta',
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(ArtworkProviderVehicle.objects.get(provider=provider).plate, 'AB123CD')

        response = self.client.post(reverse('grant_item_create', args=[artwork.pk, 'budget']), {
            'item_type': 'materials', 'concept': 'Madera', 'amount': '5000', 'images': [self.image('uno.gif'), self.image('dos.gif')],
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(artwork.grant_items.get().photos.count(), 2)

        self.client.force_login(self.admin)
        review = self.client.get(reverse('artwork_review', args=[self.event.slug, artwork.pk]))
        # Las becas las gestiona otro equipo: la revisión de ESTAFA no las muestra.
        for grant_text in ('Agregar ítem', 'Agregar gasto', 'Presupuesto', 'Rendición', 'name="grant_status"'):
            self.assertNotContains(review, grant_text)
        self.assertNotIn('grant_status', review.context['form'].fields)

        artwork.refresh_from_db()
        form = self.artwork_form({
            'kind': artwork.kind, 'title': artwork.title, 'proposal': artwork.proposal,
            'checkout_team_responsible': self.collaborator.pk, 'expected_version': artwork.version,
        }, artwork=artwork)
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        artwork.refresh_from_db()
        self.assertEqual(artwork.checkout_team_responsible, self.collaborator)
        outsider = self.artwork_form({
            'kind': artwork.kind, 'title': artwork.title, 'proposal': artwork.proposal,
            'checkout_team_responsible': self.stranger.pk, 'expected_version': artwork.version,
        }, artwork=artwork)
        self.assertFalse(outsider.is_valid())

    def test_security_boundaries(self):
        artwork = Artwork.objects.create(
            event=self.event, owner=self.owner, title='=IMPORTXML("evil")',
            proposal='Texto', status=Artwork.Status.ACTIVE,
        )
        self.client.force_login(self.owner)
        response = self.client.post(reverse('artwork_edit', args=[artwork.pk]), {
            'kind': Artwork.Kind.POPUP, 'title': '=IMPORTXML("evil")', 'proposal': 'Texto',
            'expected_version': artwork.version, 'action': 'submit', 'status': Artwork.Status.PENDING,
        })
        self.assertEqual(response.status_code, 302)
        artwork.refresh_from_db()
        self.assertEqual(artwork.status, Artwork.Status.ACTIVE)

        artwork.grant_requested = True
        artwork.grant_status = Artwork.GrantStatus.APPROVED
        artwork.checkout_completed = True
        artwork.checkout_verified_at = timezone.now()
        artwork.save()
        self.client.post(reverse('artwork_grant', args=[artwork.pk]), {
            'grant_justification': 'Otra cosa', 'grant_currency': 'ARS', 'expected_version': artwork.version,
        })
        artwork.refresh_from_db()
        self.assertEqual(artwork.grant_status, Artwork.GrantStatus.APPROVED)

        verified_checkout = self.artwork_form(
            {
                'kind': artwork.kind, 'title': artwork.title, 'proposal': artwork.proposal,
                'expected_version': artwork.version, 'checkout_completed': '',
            }, artwork=artwork,
        )
        self.assertTrue(verified_checkout.is_valid(), verified_checkout.errors)
        verified_checkout.save()
        artwork.refresh_from_db()
        self.assertTrue(artwork.checkout_completed)

        artwork.collaborators.add(self.collaborator)
        artwork.refresh_from_db()
        self.program.is_current = False
        self.program.save(update_fields=['is_current', 'updated_at'])
        historical = self.artwork_form(
            {'expected_version': artwork.version}, artwork=artwork,
        )
        self.assertTrue(historical.is_valid(), historical.errors)
        historical.save()
        self.assertTrue(artwork.collaborators.filter(pk=self.collaborator.pk).exists())

        self.stranger.is_staff = True
        self.stranger.save(update_fields=['is_staff'])
        self.client.force_login(self.stranger)
        self.assertEqual(self.client.get(reverse('artwork_edit', args=[artwork.pk])).status_code, 404)

        self.client.force_login(self.admin)
        exported = self.client.get(reverse('art_admin_export', args=[self.event.slug])).content.decode('utf-8-sig')
        self.assertIn("'=IMPORTXML", exported)
        self.assertEqual(send_art_reminders({'source': 'aws.events'}), 0)

    def test_art_responsible_manages_checkout_letter_and_evidence(self):
        artwork = Artwork.objects.create(
            event=self.event, owner=self.owner, title='Faro', proposal='Texto',
            estafa_contact=self.collaborator,
        )
        review_url = reverse('artwork_review', args=[self.event.slug, artwork.pk])
        self.client.force_login(self.collaborator)
        self.assertEqual(self.client.get(review_url).status_code, 403)

        TeamMembership.objects.create(
            team=Team.objects.get(slug=ESTAFA_SLUG), user=self.collaborator, started_on=timezone.localdate(),
        )
        dashboard = self.client.get(reverse('art_admin_dashboard', args=[self.event.slug]))
        # Al entrar, quien tiene propuestas asignadas ve las suyas.
        self.assertEqual(list(dashboard.context['artworks']), [artwork])
        self.assertEqual(dashboard.context['selected_contact'], 'me')
        response = self.client.get(review_url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Copia física recibida')

        response = self.client.post(review_url, {
            'expected_updated_at': artwork.updated_at.isoformat(),
            'status': artwork.status, 'grant_status': artwork.grant_status, 'benefit_status': artwork.benefit_status,
            'understanding_letter_physical_received': 'on',
            'understanding_letter_physical_custodian': 'Coordinación de Arte',
            'understanding_letter_physical_notes': 'Archivo físico, estante B.',
        })
        self.assertEqual(response.status_code, 302)
        artwork.refresh_from_db()
        self.assertTrue(artwork.understanding_letter_physical_received)
        self.assertEqual(artwork.understanding_letter_physical_custodian, 'Coordinación de Arte')

        # Ni ESTAFA sube evidencia de checkout antes de que se habilite.
        self.program.checkout_opens = timezone.now() - timedelta(hours=1)
        self.program.save(update_fields=['checkout_opens'])
        response = self.client.post(reverse('artwork_checkout_photo_upload', args=[artwork.pk]), {
            'caption': 'Revisar cenizas junto al acceso.',
            'images': self.image('checkout.gif'),
        })
        self.assertEqual(response.status_code, 302)
        evidence = artwork.checkout_photos.get()
        self.assertEqual(evidence.caption, 'Revisar cenizas junto al acceso.')

        self.client.force_login(self.owner)
        artwork.checkout_verified_at = timezone.now()
        artwork.save()
        self.assertEqual(
            self.client.post(reverse('artwork_checkout_photo_delete', args=[artwork.pk, evidence.pk])).status_code,
            403,
        )

    def test_approved_report_is_locked_and_checkout_requires_team_request(self):
        artwork = Artwork.objects.create(
            event=self.event, owner=self.owner, title='Faro', proposal='Texto',
            grant_status=Artwork.GrantStatus.CLOSED,
        )
        expense = ArtworkGrantItem.objects.create(
            artwork=artwork, phase=ArtworkGrantItem.Phase.EXPENSE,
            concept='Flete', amount=Decimal('1000'),
        )
        self.client.force_login(self.admin)
        self.assertEqual(
            self.client.get(reverse('grant_item_edit', args=[artwork.pk, expense.pk])).status_code,
            403,
        )
        form = ArtworkReviewForm({
            'expected_updated_at': artwork.updated_at.isoformat(),
            'checkout_verified_at': timezone.localtime().strftime('%Y-%m-%dT%H:%M'),
        }, instance=artwork)
        self.assertFalse(form.is_valid())
        self.assertIn('checkout_verified_at', form.errors)

    def test_event_admin_reviews_each_grant_item(self):
        artwork = Artwork.objects.create(
            event=self.event, owner=self.owner, title='Faro', proposal='Texto',
            grant_status=Artwork.GrantStatus.REPORTED,
        )
        item = ArtworkGrantItem.objects.create(
            artwork=artwork, phase=ArtworkGrantItem.Phase.EXPENSE,
            concept='Flete', amount=Decimal('1000'),
        )
        review_url = reverse('grant_item_review', args=[self.event.slug, artwork.pk, item.pk])

        self.client.force_login(self.stranger)
        self.assertEqual(self.client.post(review_url, {'review_status': 'approved'}).status_code, 403)

        self.client.force_login(self.admin)
        response = self.client.post(review_url, {
            'review_status': ArtworkGrantItem.ReviewStatus.REJECTED,
            'review_notes': 'Falta el comprobante del pago.',
        })
        self.assertEqual(response.status_code, 302)
        item.refresh_from_db()
        self.assertEqual(item.review_status, ArtworkGrantItem.ReviewStatus.REJECTED)
        self.assertEqual(item.review_notes, 'Falta el comprobante del pago.')

    def test_understanding_letter_windows_and_distance_waiver(self):
        # La declaración no tiene apertura, sólo cierres: pasado el cierre digital, no se puede subir.
        now = timezone.now()
        self.program.understanding_letter_digital_deadline = now - timedelta(days=1)
        self.program.understanding_letter_physical_deadline = now + timedelta(days=20)
        self.program.save()
        artwork = Artwork.objects.create(event=self.event, owner=self.owner, title='Faro', proposal='Texto')
        form = self.artwork_form({}, artwork=artwork)
        self.assertTrue(form.fields['understanding_letter'].disabled)

        waiver = ArtworkReviewForm({
            'expected_updated_at': artwork.updated_at.isoformat(),
            'understanding_letter_physical_waiver': 'on',
        }, instance=artwork)
        self.assertFalse(waiver.is_valid())
        self.assertIn('understanding_letter_physical_waiver_reason', waiver.errors)

    def test_event_checkin_requires_arrival_and_placement_detail(self):
        artwork = Artwork.objects.create(event=self.event, owner=self.owner, title='Faro', proposal='Texto')
        form = ArtworkReviewForm({
            'expected_updated_at': artwork.updated_at.isoformat(),
            'checkin_art_at': timezone.localtime().strftime('%Y-%m-%dT%H:%M'),
            'checkin_placement_changed': 'on',
        }, instance=artwork)
        self.assertFalse(form.is_valid())
        self.assertIn('checkin_arrived_at', form.errors)
        self.assertIn('checkin_placed', form.errors)
        self.assertIn('checkin_placement_change_notes', form.errors)

        artwork.understanding_letter_physical_received = True
        with self.assertRaises(ValidationError):
            artwork.full_clean()

    def test_grant_report_requires_expense_and_final_photo(self):
        artwork = Artwork.objects.create(
            event=self.event, owner=self.owner, title='Faro', proposal='Texto',
            grant_requested=True, grant_status=Artwork.GrantStatus.APPROVED,
            grant_report='Fondos utilizados según el plan.',
        )
        self.client.force_login(self.owner)
        self.client.post(reverse('grant_report_submit', args=[artwork.pk]))
        artwork.refresh_from_db()
        self.assertEqual(artwork.grant_status, Artwork.GrantStatus.APPROVED)

        ArtworkGrantItem.objects.create(
            artwork=artwork, phase=ArtworkGrantItem.Phase.EXPENSE, concept='Materiales',
            amount=100,
        )
        ArtworkPhoto.objects.create(
            artwork=artwork, image='art/gallery/final.gif', stage=ArtworkPhoto.Stage.FINAL,
            uploaded_by=self.owner,
        )
        self.client.post(reverse('grant_report_submit', args=[artwork.pk]))
        artwork.refresh_from_db()
        self.assertEqual(artwork.grant_status, Artwork.GrantStatus.REPORTED)
        photo = artwork.photos.get(stage=ArtworkPhoto.Stage.FINAL)
        self.assertEqual(
            self.client.post(reverse('artwork_photo_delete', args=[artwork.pk, photo.pk])).status_code,
            403,
        )
        self.assertTrue(artwork.photos.filter(pk=photo.pk).exists())

    def test_grant_report_blocks_expenses_above_approved_amount(self):
        artwork = Artwork.objects.create(
            event=self.event, owner=self.owner, title='Faro', proposal='Texto',
            grant_status=Artwork.GrantStatus.APPROVED, grant_approved_amount=Decimal('1000'),
            grant_report='Fondos utilizados.',
        )
        ArtworkGrantItem.objects.create(
            artwork=artwork, phase=ArtworkGrantItem.Phase.EXPENSE, concept='Materiales',
            amount=1001,
        )
        ArtworkPhoto.objects.create(
            artwork=artwork, image='art/gallery/final.gif', stage=ArtworkPhoto.Stage.FINAL,
            uploaded_by=self.owner,
        )
        self.client.force_login(self.owner)
        self.client.post(reverse('grant_report_submit', args=[artwork.pk]))
        artwork.refresh_from_db()
        self.assertEqual(artwork.grant_status, Artwork.GrantStatus.APPROVED)

    @patch('art.views.send_mail')
    def test_estafa_approves_rejects_and_reopens_registrations(self, send_mail):
        artwork = Artwork.objects.create(
            event=self.event, owner=self.owner, title='Faro', proposal='Texto',
            estafa_contact=self.stranger,
        )
        artwork.collaborators.add(self.collaborator)
        status_url = reverse('artwork_status', args=[self.event.slug, artwork.pk])
        list_url = f"{reverse('art_admin_dashboard', args=[self.event.slug])}?status=pending"
        for user in (self.owner, self.stranger):
            self.client.force_login(user)
            self.assertEqual(self.client.post(status_url, {'transition': 'approve'}).status_code, 403)

        self.client.force_login(self.admin)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(status_url, {
                'transition': 'approve', 'message': 'Nos encanta.', 'next': list_url,
            })
        self.assertRedirects(response, list_url, fetch_redirect_response=False)
        artwork.refresh_from_db()
        self.assertEqual(artwork.status, Artwork.Status.ACTIVE)
        self.assertEqual(artwork.status_changed_by, self.admin)
        self.assertEqual(artwork.review_feedback, 'Nos encanta.')
        self.assertEqual(artwork.operations_group.event, self.event)
        send_mail.assert_called_once()
        self.assertEqual(send_mail.call_args.kwargs['template_name'], 'art_status_changed')
        self.assertEqual(sorted(send_mail.call_args.kwargs['recipient_list']), ['artista@example.com', 'colab@example.com'])
        self.assertTrue(send_mail.call_args.kwargs['context']['approved'])

        self.client.post(status_url, {'transition': 'approve'})
        self.client.post(status_url, {'transition': 'reject', 'message': 'Tarde.'})
        artwork.refresh_from_db()
        self.assertEqual(artwork.status, Artwork.Status.ACTIVE)

        self.client.post(status_url, {'transition': 'reopen'})
        artwork.refresh_from_db()
        self.assertEqual(artwork.status, Artwork.Status.PENDING)
        self.assertEqual(artwork.review_feedback, '')

        self.client.post(status_url, {'transition': 'reject', 'message': ' '})
        artwork.refresh_from_db()
        self.assertEqual(artwork.status, Artwork.Status.PENDING)
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(status_url, {'transition': 'reject', 'message': 'No entra en el predio.'})
        artwork.refresh_from_db()
        self.assertEqual(artwork.status, Artwork.Status.REJECTED)
        self.assertEqual(send_mail.call_count, 2)
        self.assertFalse(send_mail.call_args.kwargs['context']['approved'])
        self.assertEqual(send_mail.call_args.kwargs['context']['artwork'].review_feedback, 'No entra en el predio.')
        # El historial guarda cada cambio de estado con su mensaje, quién y cuándo; review_feedback, sólo el último.
        sent = list(artwork.history.filter(kind='status').values_list('summary', 'detail', 'actor'))
        self.assertEqual(sent, [
            ('Aprobó la inscripción', 'Nos encanta.', self.admin.pk),
            ('Volvió a inscripción pendiente', '', self.admin.pk),
            ('Rechazó la propuesta', 'No entra en el predio.', self.admin.pk),
        ])
        review = self.client.get(reverse('artwork_review', args=[self.event.slug, artwork.pk]))
        self.assertContains(review, 'id="history-title"')
        self.assertContains(review, 'Nos encanta.')
        self.assertContains(review, 'No entra en el predio.')
        self.assertTrue(all(
            field.disabled for name, field in self.artwork_form({}, artwork=artwork).fields.items()
            if name != 'expected_version'
        ))
        self.assertFalse(any(
            field.disabled for name, field in self.artwork_form({}, artwork=artwork, actor=self.admin).fields.items()
            if name in ('title', 'proposal')
        ))

    def test_checkout_opens_on_its_date_and_the_team_submits_it(self):
        artwork = Artwork.objects.create(
            event=self.event, owner=self.owner, title='Faro', proposal='Texto',
            status=Artwork.Status.ACTIVE, estafa_contact=self.collaborator,
        )
        pending = Artwork.objects.create(event=self.event, owner=self.owner, title='Nube')
        self.assertEqual(artwork.stage, Artwork.Status.ACTIVE)
        self.client.force_login(self.owner)
        edit_url = reverse('artwork_edit', args=[artwork.pk])
        self.client.post(edit_url, {'title': 'Faro', 'expected_version': artwork.version, 'action': 'checkout'})
        artwork.refresh_from_db()
        self.assertEqual(artwork.status, Artwork.Status.ACTIVE)

        # Que empiece el evento no alcanza: el checkout abre con su fecha.
        self.event.start = timezone.now() - timedelta(hours=1)
        self.event.save(update_fields=['start'])
        self.assertEqual(Artwork.objects.get(pk=artwork.pk).stage, Artwork.Status.ACTIVE)
        self.program.checkout_opens = timezone.now() - timedelta(minutes=1)
        self.program.save(update_fields=['checkout_opens'])
        artwork.refresh_from_db()
        pending.refresh_from_db()
        self.assertEqual(artwork.stage, Artwork.CHECKOUT_PENDING)
        self.assertEqual(artwork.stage_label, 'Checkout pendiente')
        self.assertEqual(pending.stage, Artwork.Status.PENDING)
        self.assertNotContains(self.client.get(reverse('artwork_edit', args=[pending.pk])), 'Enviar checkout')
        self.assertContains(self.client.get(edit_url), 'Enviar checkout')

        self.client.post(edit_url, {
            'title': 'Faro', 'checkout_notes': 'Quedó limpio.', 'expected_version': artwork.version, 'action': 'checkout',
        })
        artwork.refresh_from_db()
        self.assertEqual(artwork.checkout_notes, 'Quedó limpio.')
        self.assertEqual(artwork.status, Artwork.Status.ACTIVE)

        ArtworkCheckoutPhoto.objects.create(artwork=artwork, image=self.image('final.gif'))
        with patch('art.views.send_mail') as send_mail, self.captureOnCommitCallbacks(execute=True):
            self.client.post(edit_url, {'title': 'Faro', 'checkout_notes': 'Quedó limpio.', 'expected_version': artwork.version, 'action': 'checkout'})
        artwork.refresh_from_db()
        self.assertEqual(artwork.status, Artwork.Status.CHECKOUT_SUBMITTED)
        self.assertTrue(artwork.checkout_completed)
        self.assertIsNotNone(artwork.checkout_requested_at)
        # El contacto de ESTAFA recibe el aviso para verificarlo.
        send_mail.assert_called_once()
        self.assertEqual(send_mail.call_args.kwargs['template_name'], 'art_checkout_submitted')
        self.assertEqual(send_mail.call_args.kwargs['recipient_list'], ['colab@example.com'])

        # El contacto verifica el checkout como miembro de ESTAFA.
        TeamMembership.objects.create(
            team=Team.objects.get(slug=ESTAFA_SLUG), user=self.collaborator, started_on=timezone.localdate(),
        )
        self.client.force_login(self.collaborator)
        review_url = reverse('artwork_review', args=[self.event.slug, artwork.pk])
        required = {'grant_status': artwork.grant_status, 'benefit_status': artwork.benefit_status}
        self.client.post(review_url, {
            **required,
            'expected_updated_at': artwork.updated_at.isoformat(),
            'checkout_verified_at': timezone.localtime().strftime('%Y-%m-%dT%H:%M'),
        })
        artwork.refresh_from_db()
        self.assertEqual(artwork.status, Artwork.Status.CHECKOUT_VERIFIED)
        self.assertEqual(artwork.status_changed_by, self.collaborator)
        self.client.post(review_url, {**required, 'expected_updated_at': artwork.updated_at.isoformat(), 'checkout_verified_at': ''})
        artwork.refresh_from_db()
        self.assertEqual(artwork.status, Artwork.Status.CHECKOUT_SUBMITTED)

    def test_admin_list_is_alphabetical_hides_rejected_and_filters_by_stage(self):
        for title, status in (
            ('Activa', Artwork.Status.ACTIVE), ('Enviada', Artwork.Status.CHECKOUT_SUBMITTED),
            ('Pendiente', Artwork.Status.PENDING), ('Rechazada', Artwork.Status.REJECTED),
        ):
            Artwork.objects.create(event=self.event, owner=self.owner, title=title, status=status)
        self.client.force_login(self.admin)
        url = reverse('art_admin_dashboard', args=[self.event.slug])
        titles = [artwork.title for artwork in self.client.get(url).context['artworks']]
        # Siempre alfabético (sin distinguir mayúsculas) y sin las rechazadas, salvo que se filtre por ese estado.
        self.assertEqual(titles, ['Activa', 'Enviada', 'Pendiente'])
        self.assertEqual([a.title for a in self.client.get(url, {'status': 'rejected'}).context['artworks']], ['Rechazada'])
        # El filtro de estado acepta varios a la vez.
        response = self.client.get(url, {'status': ['pending', 'rejected']})
        self.assertEqual([a.title for a in response.context['artworks']], ['Pendiente', 'Rechazada'])
        self.assertEqual(response.context['status_summary'], '2 estados')
        self.assertNotContains(self.client.get(url), 'value="approve"')

        self.assertEqual([a.title for a in self.client.get(url, {'status': 'checkout_pending'}).context['artworks']], [])
        self.program.checkout_opens = timezone.now() - timedelta(hours=1)
        self.program.save(update_fields=['checkout_opens'])
        self.assertEqual([a.title for a in self.client.get(url, {'status': 'checkout_pending'}).context['artworks']], ['Activa'])
        self.assertEqual([a.title for a in self.client.get(url, {'status': 'active'}).context['artworks']], [])

    def test_status_migration_maps_previous_values(self):
        new_status = import_module('art.migrations.0004_artwork_status_lifecycle').new_status
        verified_at = timezone.now()
        for old, completed, verified, expected in (
            ('draft', False, None, 'pending'), ('submitted', False, None, 'pending'),
            ('changes', False, None, 'pending'), ('accepted', False, None, 'active'),
            ('installed', True, None, 'checkout'), ('accepted', True, verified_at, 'verified'),
            ('completed', True, verified_at, 'verified'), ('rejected', False, None, 'rejected'),
            ('cancelled', False, None, 'rejected'),
        ):
            self.assertEqual(new_status(old, completed, verified), expected, old)

    def test_only_one_current_art_program(self):
        other_event = Event.objects.create(
            name='Otro', slug='otro', start=timezone.now() + timedelta(days=50), end=timezone.now() + timedelta(days=51),
            transfers_enabled_until=timezone.now() + timedelta(days=40), header_image='events/heros/no-image.jpg', title='Otro', description='Otro',
        )
        with self.assertRaises(IntegrityError), transaction.atomic():
            ArtProgram.objects.create(event=other_event, is_current=True)
