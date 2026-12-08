import re
from decimal import Decimal

from django import forms
from django.contrib.auth.models import User
from django.db.models import Q
from django.utils import timezone
from django.utils.html import format_html

from html import escape

from . import richtext
from .estafa import ART_TEAMS, BECAS_SLUG, ESTAFA_SLUG, MAD_SLUG, art_team_names, estafa_members
from .models import (
    Artwork, ArtworkFile, ArtworkGrantItem,
    ArtworkPhoto, ArtworkProvider, ArtworkProviderVehicle, EstafaNotificationPreference,
)
from .templatetags.art_format import person_label, person_name

# La potencia del sonido se escribe con su unidad: «1200 W», «1,2 kW», «100 dB», «100 decibeles».
SOUND_UNIT = re.compile(r'\d.*?(?<![a-z])(k?w|watts?|db|decibel(es)?)\b', re.IGNORECASE)


class LocalizedDecimalField(forms.DecimalField):
    """Accept both Argentine (150.000,00) and canonical (150000.00) input."""

    def to_python(self, value):
        if isinstance(value, str):
            value = value.strip().replace(' ', '')
            if ',' in value:
                value = value.replace('.', '').replace(',', '.')
        return super().to_python(value)


ARTWORK_BLOCK_FIELDS = {
    'proposal': (
        'title', 'proposal', 'dimensions', 'materials', 'technical_needs', 'transport_plan',
        'uses_sound', 'uses_fire', 'fire_details', 'extinguishing_plan', 'sound_power',
        'safety_plan', 'safety_responsible_email', 'burns', 'burn_preferred_time', 'burn_company', 'wants_support_camp',
        'needs_mad_assistance', 'is_movable', 'has_own_mobility', 'files_url',
    ),
    'guide': ('public_title', 'public_description', 'preferred_location'),
    'checkout': ('checkout_team_responsible', 'checkout_notes'),
    'understanding_letter_digital': ('understanding_letter', 'third_party_liability_accepted'),
}

# La beca se pide en su propia pantalla, con su propio formulario.
GRANT_PAYEE_FIELDS = ('grant_payee_name', 'grant_payee_tax_id', 'grant_payee_account')
GRANT_BLOCK_FIELDS = {
    'grant': (
        'grant_justification', 'grant_currency', 'grant_requested_amount',
        *GRANT_PAYEE_FIELDS, 'grant_terms_accepted',
    ),
    'grant_report': ('grant_report',),
}
# Mientras la beca no se decide, el equipo sigue editando su solicitud.
GRANT_REQUEST_EDITABLE = (
    Artwork.GrantStatus.NOT_REQUESTED, Artwork.GrantStatus.PENDING, Artwork.GrantStatus.INFO_REQUIRED,
)
# La beca cubre sólo materiales y equipamiento. El presupuesto también admite mano de obra y proveedores,
# para mostrarlo completo; la rendición es sólo de lo que cubre la beca.
GRANT_ITEM_TYPES = {
    ArtworkGrantItem.Phase.BUDGET: (
        *ArtworkGrantItem.FUNDABLE_TYPES, ArtworkGrantItem.ItemType.LABOR, ArtworkGrantItem.ItemType.SERVICE,
    ),
    ArtworkGrantItem.Phase.EXPENSE: ArtworkGrantItem.FUNDABLE_TYPES,
}
# A partir de qué monto se pide una confirmación extra, en cada moneda.
LARGE_AMOUNT = {Artwork.GrantCurrency.ARS: Decimal('1000000'), Artwork.GrantCurrency.USD: Decimal('1000')}
LARGE_AMOUNT_LABEL = 'Confirmo que el monto es correcto'
LARGE_AMOUNT_HELP = 'En montos grandes pedimos una confirmación extra, para evitar errores de ceros o separadores.'


def _money_widget(currency=None):
    attrs = {'inputmode': 'decimal', 'autocomplete': 'off', 'data-money-input': 'true'}
    if currency:
        attrs['data-confirm-from'] = str(LARGE_AMOUNT[currency])
    return forms.TextInput(attrs=attrs)


def valid_tax_id(digits):
    """CUIT o CUIL: 11 dígitos, el último es el verificador."""
    if len(digits) != 11 or not digits.isdigit():
        return False
    check = 11 - sum(int(digit) * weight for digit, weight in zip(digits, (5, 4, 3, 2, 7, 6, 5, 4, 3, 2))) % 11
    return {11: 0}.get(check, check) == int(digits[10])


PAYEE_ALIAS = re.compile(r'[A-Za-z0-9.-]{6,20}')


def _block_locked(program, block, is_manager):
    """Nadie edita un bloque antes de que se habilite; después del cierre, sólo ESTAFA."""
    state = program.checkpoint_state(block)
    return state == 'upcoming' or (state == 'closed' and not is_manager)


def _estafa_contacts(artwork):
    return User.objects.filter(
        Q(pk__in=estafa_members().values('pk')) | Q(pk=artwork.estafa_contact_id),
    ).select_related('profile').order_by('first_name', 'last_name', 'email')


def _limit_to_team(field, artwork):
    """El responsable del checkout se elige entre las personas del equipo de la instalación."""
    field.queryset = User.objects.filter(
        pk__in=artwork.team_members().values('user'),
    ).order_by('first_name', 'last_name', 'email')
    field.label_from_instance = person_label
    field.empty_label = 'Elegí una persona del equipo'


class EstafaContactChoiceField(forms.ModelChoiceField):
    def label_from_instance(self, user):
        return person_label(user)


class NormalizedNewlinesMixin:
    """Los textareas envían cada salto de línea como \\r\\n, pero el navegador lo cuenta como un carácter.

    Se guarda como \\n para que el límite del servidor coincida con el contador y el maxlength del navegador.
    """

    def full_clean(self):
        if self.is_bound:
            normalize = lambda value: value.replace('\r\n', '\n').replace('\r', '\n') if isinstance(value, str) else value
            data = self.data.copy()
            if hasattr(data, 'setlist'):
                for key in data:
                    data.setlist(key, [normalize(value) for value in data.getlist(key)])
            else:
                data = {key: normalize(value) for key, value in data.items()}
            self.data = data
        super().full_clean()


class InvalidFieldsMixin(NormalizedNewlinesMixin):
    """Marca en rojo cada campo con error y lo asocia a su mensaje para lectores de pantalla."""

    def full_clean(self):
        super().full_clean()
        for name in self.errors:
            if name not in self.fields:
                continue
            attrs = self.fields[name].widget.attrs
            attrs['aria-invalid'] = 'true'
            attrs['aria-describedby'] = f'{self[name].id_for_label}-error'
            if 'is-invalid' not in attrs.get('class', ''):
                attrs['class'] = f"{attrs.get('class', '')} is-invalid".strip()


class ArtworkContactForm(NormalizedNewlinesMixin, forms.ModelForm):
    estafa_contact = EstafaContactChoiceField(
        queryset=User.objects.none(), required=False, empty_label='Sin contacto',
        label='Contacto de ESTAFA',
        widget=forms.Select(attrs={'class': 'form-select', 'aria-describedby': 'contact-help'}),
    )

    class Meta:
        model = Artwork
        fields = ('estafa_contact',)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['estafa_contact'].queryset = _estafa_contacts(self.instance)


class ArtworkForm(InvalidFieldsMixin, forms.ModelForm):
    BLOCK_FIELDS = ARTWORK_BLOCK_FIELDS

    safety_responsible_email = forms.EmailField(
        required=False,
        label='Responsable de seguridad',
        help_text='Debe ser el email de un perfil ya registrado en la aplicación.',
    )
    expected_version = forms.IntegerField(widget=forms.HiddenInput, required=False)

    class Meta:
        model = Artwork
        fields = [field for fields in ARTWORK_BLOCK_FIELDS.values() for field in fields]
        widgets = {
            'proposal': forms.Textarea(attrs={'rows': 8}),
            'materials': forms.Textarea(attrs={'rows': 5}),
            'transport_plan': forms.Textarea(attrs={'rows': 3}),
            'technical_needs': forms.Textarea(attrs={'rows': 5}),
            'fire_details': forms.Textarea(attrs={'rows': 5}),
            'extinguishing_plan': forms.Textarea(attrs={'rows': 5}),
            'safety_plan': forms.Textarea(attrs={'rows': 5}),
            'files_url': forms.URLInput(attrs={'placeholder': 'https://…'}),
            'sound_power': forms.TextInput(attrs={'placeholder': '1200 W'}),
            'public_description': forms.Textarea(attrs={'rows': 6}),
            'checkout_notes': forms.Textarea(attrs={'rows': 5}),
        }

    def __init__(self, *args, program, owner, actor=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.program = program
        self.owner = owner
        self.actor = actor or owner
        self.is_manager = self.instance.pk and self.instance.can_manage(self.actor)
        self.is_contributor = self.instance.pk and self.instance.can_edit(self.actor)

        for field in self.fields.values():
            if isinstance(field.widget, forms.CheckboxInput):
                field.widget.attrs.setdefault('role', 'switch')
            field.widget.attrs.setdefault('class', 'form-check-input' if isinstance(field.widget, forms.CheckboxInput) else 'form-control')
            field.widget.attrs['form'] = 'artwork-form'
        self.fields['checkout_team_responsible'].widget.attrs['class'] = 'form-select'
        self.fields['burn_company'].widget.attrs['class'] = 'form-select'
        self.fields['burn_company'].choices = [('', 'Elegí una opción'), *Artwork.BurnCompany.choices]
        self.fields['safety_responsible_email'].widget.attrs.update({'class': 'form-control', 'placeholder': 'persona@ejemplo.com'})
        description_limit = program.public_description_max_length
        self.fields['public_description'].max_length = description_limit
        self.fields['public_description'].widget.attrs.update({
            'maxlength': description_limit,
            'data-character-count': 'public-description-count',
        })
        self.fields['public_description'].help_text = f'Máximo {description_limit} caracteres.'
        if self.instance.safety_responsible_id:
            self.fields['safety_responsible_email'].initial = self.instance.safety_responsible.email
        self.fields['expected_version'].initial = self.instance.version if self.instance.pk else None
        _limit_to_team(self.fields['checkout_team_responsible'], self.instance)
        if self.instance.pk and not self.is_manager and not self.is_contributor:
            for name, field in self.fields.items():
                if name != 'expected_version':
                    field.disabled = True

        # El título identifica la instalación; la descripción se puede completar después.
        self.fields['title'].required = True
        self.fields['title'].help_text = 'Podés cambiar el nombre cuando quieras.'
        self.fields['proposal'].required = False
        self.fields['safety_plan'].label = 'Plan de seguridad'
        self.fields['proposal'].help_text = (
            'Esto lo lee ESTAFA para entender qué querés construir. Contalo con todo el detalle que puedas: '
            'qué es, cómo se ve, cómo se arma y qué puede hacer la gente ahí. No es el texto para el público: '
            'ese va en Folleto.'
        )
        self.fields['proposal'].widget.attrs['placeholder'] = (
            'Por ejemplo: una pata de conejo de madera de 3 m de alto, forrada en tela. De noche se ilumina desde adentro '
            'con tiras LED. La gente puede tocarla y pedir un deseo. La armamos en dos días con cuatro personas.'
        )

        checkout_locked = self.instance.status not in (Artwork.Status.ACTIVE, Artwork.Status.CHECKOUT_SUBMITTED)
        if self.instance.checkout_verified_at or (checkout_locked and not self.is_manager):
            for name in self.BLOCK_FIELDS['checkout']:
                self.fields[name].disabled = True

        if not self.is_manager and (not program.is_current or self.instance.status == Artwork.Status.REJECTED):
            for name, field in self.fields.items():
                if name != 'expected_version':
                    field.disabled = True
        for block, fields in self.BLOCK_FIELDS.items():
            if block == 'proposal' and not self.instance.pk:
                continue
            if _block_locked(program, block, self.is_manager):
                for name in fields:
                    if name in self.fields:
                        self.fields[name].disabled = True

    def clean_safety_responsible_email(self):
        email = self.cleaned_data['safety_responsible_email'].lower()
        if not email:
            return None
        user = User.objects.filter(email__iexact=email, profile__isnull=False).first()
        if not user:
            raise forms.ValidationError('Ese email no corresponde a un perfil registrado.')
        return user

    def clean(self):
        cleaned = super().clean()
        now = timezone.now()
        if not self.instance.pk and not self.program.registration_is_open(now):
            self.add_error(None, 'La inscripción de propuestas de Arte está cerrada.')


        if self.instance.pk and self.is_bound:
            expected = cleaned.get('expected_version')
            current = Artwork.objects.filter(pk=self.instance.pk).values_list('version', flat=True).first()
            if expected != current:
                self.add_error(None, 'Otra persona guardó cambios mientras editabas. Recargá la página antes de volver a guardar.')

            closed = []
            for block, fields in self.BLOCK_FIELDS.items():
                if _block_locked(self.program, block, self.is_manager) and any(name in self.data for name in fields):
                    closed.append(block)
            if closed:
                self.add_error(None, 'Una fecha límite venció mientras editabas. Recargá la página: no se guardó ningún cambio.')

        if cleaned.get('uses_fire') and not self.fields['uses_fire'].disabled:
            for field in ('fire_details', 'extinguishing_plan', 'safety_responsible_email'):
                if not cleaned.get(field) and not self.fields[field].disabled:
                    self.add_error(field, 'Completá este campo para una instalación que utiliza fuego.')
        sound_power = cleaned.get('sound_power')
        if cleaned.get('uses_sound') and sound_power and not SOUND_UNIT.search(sound_power):
            self.add_error('sound_power', 'Aclará la unidad: watts (W) o decibeles (dB).')
        return cleaned

    def save(self, commit=True):
        artwork = super().save(commit=False)
        artwork.safety_responsible = self.cleaned_data.get('safety_responsible_email')
        if artwork.pk:
            artwork.version += 1
        if commit:
            artwork.save()
        return artwork


class ArtworkGrantForm(InvalidFieldsMixin, forms.ModelForm):
    """Solicitud y rendición de la beca, en la pantalla de la beca."""

    BLOCK_FIELDS = GRANT_BLOCK_FIELDS

    expected_version = forms.IntegerField(widget=forms.HiddenInput, required=False)
    grant_requested_amount = LocalizedDecimalField(
        required=False, max_digits=14, decimal_places=2, min_value=Decimal('0.01'), label='Monto que pedís',
        help_text='En la moneda de la beca. No puede superar el presupuesto de materiales y equipamiento.',
        widget=_money_widget(),
    )
    grant_terms_accepted = forms.BooleanField(required=False)

    class Meta:
        model = Artwork
        fields = (
            'grant_justification', 'grant_currency', 'grant_requested_amount',
            *GRANT_PAYEE_FIELDS, 'grant_report',
        )
        widgets = {
            'grant_justification': forms.Textarea(attrs={'rows': 6}),
            'grant_report': forms.Textarea(attrs={'rows': 8}),
            'grant_payee_tax_id': forms.TextInput(attrs={'inputmode': 'numeric', 'maxlength': 13}),
        }
        help_texts = {
            'grant_currency': 'Todo va en esta moneda: el presupuesto, el monto que pedís y la rendición. Al cambiarla se guarda la solicitud.',
            'grant_payee_tax_id': 'Con guiones: 20-12345678-9.',
            'grant_payee_account': 'El CBU o CVU tiene 22 dígitos.',
        }

    def __init__(self, *args, program, actor, **kwargs):
        super().__init__(*args, **kwargs)
        self.program = program
        self.actor = actor
        # La beca la gestionan Becas y ESTAFA.
        self.is_manager = self.instance.can_manage_grant(actor)
        # Los datos de cobro los ven el equipo de la propuesta y quienes gestionan becas.
        self.show_payee = self.is_manager or self.instance.can_edit(actor)
        if not self.show_payee:
            for name in GRANT_PAYEE_FIELDS:
                del self.fields[name]
        # CharField con max_length recorta antes de normalizar: el CUIT llega con guiones.
        if self.show_payee:
            self.fields['grant_payee_tax_id'].max_length = None
            self.fields['grant_payee_tax_id'].validators = []
            self.fields['grant_payee_account'].max_length = None
            self.fields['grant_payee_account'].validators = []
            self.fields['grant_payee_tax_id'].widget.attrs['maxlength'] = 13
            saved = self.instance.grant_payee_tax_id
            if len(saved) == 11:
                self.initial['grant_payee_tax_id'] = f'{saved[:2]}-{saved[2:10]}-{saved[10]}'
            self.fields['grant_payee_account'].widget.attrs['maxlength'] = 30
        terms = self.fields['grant_terms_accepted']
        terms.label = format_html(
            'Acepto las condiciones de la beca descriptas en el <a href="{}" target="_blank" rel="noopener">reglamento</a>',
            program.grant_rules_url,
        ) if program.grant_rules_url else 'Acepto las condiciones de la beca descriptas en el reglamento'
        terms.initial = bool(self.instance.grant_terms_accepted_at)
        for field in self.fields.values():
            if isinstance(field.widget, forms.CheckboxInput):
                field.widget.attrs.setdefault('role', 'switch')
                field.widget.attrs.setdefault('class', 'form-check-input')
            field.widget.attrs.setdefault('class', 'form-select' if isinstance(field.widget, forms.Select) else 'form-control')
            field.widget.attrs['form'] = 'grant-form'
        self.fields['expected_version'].initial = self.instance.version
        if program.grant_max_percent:
            self.fields['grant_requested_amount'].help_text = (
                f'En la moneda de la beca. No puede superar el {program.grant_max_percent} % del presupuesto de materiales y equipamiento.'
            )

        locked = set()
        # La solicitud se edita hasta que se aprueba.
        if self.instance.grant_status not in GRANT_REQUEST_EDITABLE:
            locked.update(self.BLOCK_FIELDS['grant'])
        if self.instance.grant_status == Artwork.GrantStatus.CLOSED or (
            not self.is_manager
            and self.instance.grant_status not in (Artwork.GrantStatus.APPROVED, Artwork.GrantStatus.PAID)
        ):
            locked.add('grant_report')
        if not self.is_manager and (
            not self.instance.can_edit(actor) or not program.is_current
            or self.instance.status == Artwork.Status.REJECTED
        ):
            locked.update(self.fields)
        for block, fields in self.BLOCK_FIELDS.items():
            if _block_locked(program, block, self.is_manager):
                locked.update(fields)
        for name in locked:
            if name in self.fields and name != 'expected_version':
                self.fields[name].disabled = True

    @property
    def is_read_only(self):
        return all(field.disabled for name, field in self.fields.items() if name != 'expected_version')

    def clean_grant_payee_tax_id(self):
        value = self.cleaned_data.get('grant_payee_tax_id') or ''
        digits = re.sub(r'[\s.-]', '', value)
        if not digits:
            return ''
        if not digits.isdigit() or len(digits) != 11:
            raise forms.ValidationError('El CUIT o CUIL tiene 11 números. Escribilo con guiones, así: 20-12345678-9.')
        if not valid_tax_id(digits):
            raise forms.ValidationError('Ese CUIT o CUIL no es válido: revisá que los números estén bien copiados.')
        return digits

    def clean_grant_payee_account(self):
        value = re.sub(r'\s', '', self.cleaned_data.get('grant_payee_account') or '')
        if not value:
            return ''
        if value.isdigit():
            if len(value) != 22:
                raise forms.ValidationError('El CBU o CVU tiene 22 dígitos.')
        elif not PAYEE_ALIAS.fullmatch(value):
            raise forms.ValidationError('Ingresá un CBU o CVU de 22 dígitos, o un alias de 6 a 20 letras, números, puntos o guiones.')
        return value

    def clean(self):
        cleaned = super().clean()
        if self.is_bound:
            current = Artwork.objects.filter(pk=self.instance.pk).values_list('version', flat=True).first()
            if cleaned.get('expected_version') != current:
                self.add_error(None, 'Otra persona guardó cambios mientras editabas. Recargá la página antes de volver a guardar.')
            if any(
                _block_locked(self.program, block, self.is_manager) and any(name in self.data for name in fields)
                for block, fields in self.BLOCK_FIELDS.items()
            ):
                self.add_error(None, 'Una fecha límite venció mientras editabas. Recargá la página: no se guardó ningún cambio.')
        return cleaned

    def save(self, commit=True):
        artwork = super().save(commit=False)
        if not self.fields['grant_terms_accepted'].disabled:
            accepted = self.cleaned_data.get('grant_terms_accepted')
            if accepted and not artwork.grant_terms_accepted_at:
                artwork.grant_terms_accepted_at, artwork.grant_terms_accepted_by = timezone.now(), self.actor
            elif not accepted:
                artwork.grant_terms_accepted_at = artwork.grant_terms_accepted_by = None
        artwork.version += 1
        if commit:
            artwork.save()
        return artwork


class ArtworkGrantItemForm(InvalidFieldsMixin, forms.ModelForm):
    """Un ítem del presupuesto o de la rendición. El monto va en la moneda de la beca."""
    expected_updated_at = forms.CharField(widget=forms.HiddenInput, required=False)
    amount = LocalizedDecimalField(max_digits=14, decimal_places=2, min_value=Decimal('0.01'))
    confirm_large_amount = forms.BooleanField(required=False, label=LARGE_AMOUNT_LABEL, help_text=LARGE_AMOUNT_HELP)

    class Meta:
        model = ArtworkGrantItem
        fields = ('item_type', 'concept', 'details', 'amount')
        widgets = {'details': forms.Textarea(attrs={'rows': 5})}

    def __init__(self, *args, phase, **kwargs):
        super().__init__(*args, **kwargs)
        self.phase = phase
        self.currency = self.instance.artwork.grant_currency
        self.fields['amount'].label = 'Monto'
        # Un ítem viejo conserva su tipo aunque ya no se ofrezca.
        offered = GRANT_ITEM_TYPES[phase]
        self.fields['item_type'].choices = [
            choice for choice in ArtworkGrantItem.ItemType.choices
            if choice[0] in offered or (self.instance.pk and choice[0] == self.instance.item_type)
        ]
        self.fields['amount'].widget = _money_widget(self.currency)
        self.fields['images'] = MultipleImageField(required=False, label='Imágenes o comprobantes')
        self.fields['images'].help_text = 'Podés seleccionar varias imágenes. Máximo 10 MB por archivo.'
        self.fields['images'].widget.attrs.update({'accept': 'image/*', 'data-image-preview': 'true'})
        self.fields['expected_updated_at'].initial = self.instance.updated_at.isoformat() if self.instance.pk else ''
        self.order_fields(['item_type', 'concept', 'details', 'amount', 'images', 'confirm_large_amount'])
        for field in self.fields.values():
            field.widget.attrs.setdefault('class', 'form-select' if isinstance(field.widget, forms.Select) else 'form-control')

    def clean_images(self):
        images = self.cleaned_data['images']
        if len(images) > 10:
            raise forms.ValidationError('Podés subir hasta 10 imágenes por vez.')
        if any(image.size > 10 * 1024 * 1024 for image in images):
            raise forms.ValidationError('Cada imagen puede pesar hasta 10 MB.')
        if self.instance.pk and self.instance.photos.count() + len(images) > 30:
            raise forms.ValidationError('Cada ítem admite hasta 30 imágenes.')
        return images

    def clean(self):
        cleaned = super().clean()
        if self.instance.pk and self.is_bound:
            expected = cleaned.get('expected_updated_at')
            if not expected or expected != self.instance.updated_at.isoformat():
                self.add_error(None, 'Otra persona modificó este ítem. Recargá la página antes de volver a guardar.')
        amount = cleaned.get('amount')
        if amount and amount >= LARGE_AMOUNT[self.currency] and not cleaned.get('confirm_large_amount'):
            self.add_error('confirm_large_amount', 'Confirmá el monto antes de guardar.')
        return cleaned

    def save(self, commit=True):
        item = super().save(commit=False)
        item.phase = self.phase
        if commit:
            item.save()
        return item


_GS = Artwork.GrantStatus

# Lo que Becas y ESTAFA pueden hacer con una beca según en qué estado está: el estado es la
# consecuencia de la acción. `to` en None deja el estado como está o lo resuelve la vista.
GRANT_ACTIONS = {
    'approve': {
        'label': 'Aprobar', 'icon': 'fa-check', 'style': 'primary', 'submit': 'Aprobar la beca',
        'from': (_GS.PENDING, _GS.INFO_REQUIRED), 'to': _GS.APPROVED,
        'fields': ('amount', 'notes'), 'required': ('amount',),
    },
    'request_info': {
        'label': 'Pedir información', 'icon': 'fa-circle-question', 'submit': 'Pedir información',
        'from': (_GS.PENDING, _GS.INFO_REQUIRED), 'to': _GS.INFO_REQUIRED,
        'fields': ('notes',), 'required': ('notes',),
    },
    'reject': {
        'label': 'No aprobar', 'icon': 'fa-xmark', 'style': 'danger', 'submit': 'No aprobar la beca',
        'from': (_GS.PENDING, _GS.INFO_REQUIRED), 'to': _GS.REJECTED, 'fields': ('notes',),
    },
    'pay': {
        'label': 'Registrar pago', 'icon': 'fa-money-bill-transfer', 'style': 'primary', 'submit': 'Registrar pago',
        'from': (_GS.APPROVED,), 'to': _GS.PAID, 'fields': ('paid_at', 'reference'), 'required': ('paid_at',),
    },
    'change_amount': {
        'label': 'Cambiar monto aprobado', 'icon': 'fa-pen', 'submit': 'Guardar monto',
        'from': (_GS.APPROVED,), 'to': None, 'fields': ('amount', 'notes'), 'required': ('amount',),
    },
    'back_to_pending': {
        'label': 'Volver a pendiente', 'icon': 'fa-rotate-left', 'style': 'discreet',
        'from': (_GS.APPROVED,), 'to': _GS.PENDING,
    },
    'reopen': {
        'label': 'Reabrir', 'icon': 'fa-rotate-left', 'style': 'discreet',
        'from': (_GS.REJECTED,), 'to': _GS.PENDING,
    },
    'fix_payment': {
        'label': 'Corregir pago', 'icon': 'fa-pen', 'style': 'discreet', 'submit': 'Guardar pago',
        'from': (_GS.PAID,), 'to': None, 'fields': ('paid_at', 'reference'), 'required': ('paid_at',),
    },
    'approve_report': {
        'label': 'Aprobar rendición', 'icon': 'fa-check', 'style': 'primary',
        'from': (_GS.REPORTED,), 'to': _GS.CLOSED,
    },
    'request_report_changes': {
        'label': 'Pedir cambios en la rendición', 'icon': 'fa-circle-question', 'submit': 'Pedir cambios',
        'from': (_GS.REPORTED,), 'to': None, 'fields': ('notes',), 'required': ('notes',),
    },
    'reopen_report': {
        'label': 'Reabrir rendición', 'icon': 'fa-rotate-left', 'style': 'discreet',
        'from': (_GS.CLOSED,), 'to': _GS.REPORTED,
    },
}


def grant_actions_for(artwork):
    return [key for key, action in GRANT_ACTIONS.items() if artwork.grant_status in action['from']]


def _localized_amount(value):
    """450000.00 → «450.000,00», como lo escribe y lo lee la gente."""
    return f'{value:,.2f}'.replace(',', 'X').replace('.', ',').replace('X', '.')


class ArtworkGrantActionForm(NormalizedNewlinesMixin, forms.Form):
    """Los datos que pide una acción sobre la beca (aprobar, registrar el pago…). La toman Becas y ESTAFA."""

    amount = LocalizedDecimalField(max_digits=14, decimal_places=2, min_value=Decimal('1'))
    notes = forms.CharField(
        label='Devolución sobre la beca', widget=forms.Textarea(attrs={'rows': 3}),
        help_text='La lee el equipo de la propuesta en la pantalla de la beca y le llega por email.',
    )
    paid_at = forms.DateField(label='Fecha de pago', widget=forms.DateInput(attrs={'type': 'date'}, format='%Y-%m-%d'))
    reference = forms.CharField(label='Referencia del pago', max_length=200, help_text='Interna: el equipo no la ve.')
    confirm_large_amount = forms.BooleanField(required=False, label=LARGE_AMOUNT_LABEL, help_text=LARGE_AMOUNT_HELP)
    expected_version = forms.IntegerField(widget=forms.HiddenInput, required=False)

    REQUIRED_MESSAGES = {
        'amount': 'Indicá el monto aprobado.',
        'notes': 'Contale al equipo qué falta.',
        'paid_at': 'Indicá la fecha de pago.',
    }

    def __init__(self, *args, artwork, action, **kwargs):
        super().__init__(*args, **kwargs)
        self.artwork, self.action, self.spec = artwork, action, GRANT_ACTIONS[action]
        self.currency = artwork.grant_currency
        wanted, required = self.spec.get('fields', ()), self.spec.get('required', ())
        for name in ('amount', 'notes', 'paid_at', 'reference', 'confirm_large_amount'):
            if name not in wanted and not (name == 'confirm_large_amount' and 'amount' in wanted):
                del self.fields[name]
        for name in wanted:
            self.fields[name].required = name in required
            if name in required:
                self.fields[name].error_messages['required'] = self.REQUIRED_MESSAGES[name]
        if 'amount' in self.fields:
            self.fields['amount'].label = f'Monto aprobado en {self.currency}'
            self.fields['amount'].widget = _money_widget(self.currency)
            current = artwork.grant_approved_amount or artwork.grant_requested_amount
            self.fields['amount'].initial = _localized_amount(current) if current else None
        if 'notes' in self.fields and action == 'change_amount':
            self.fields['notes'].initial = artwork.grant_decision_notes
        if 'paid_at' in self.fields:
            self.fields['paid_at'].initial = artwork.grant_paid_at or timezone.localdate()
        if 'reference' in self.fields:
            self.fields['reference'].initial = artwork.grant_payment_reference
        self.fields['expected_version'].initial = artwork.version
        for field in self.fields.values():
            if isinstance(field.widget, forms.CheckboxInput):
                field.widget.attrs.setdefault('class', 'form-check-input')
            field.widget.attrs.setdefault('class', 'form-control')

    @property
    def needs_input(self):
        return bool(self.spec.get('fields'))

    def clean(self):
        cleaned = super().clean()
        current = Artwork.objects.filter(pk=self.artwork.pk).values_list('version', flat=True).first()
        if cleaned.get('expected_version') != current:
            self.add_error(None, 'Otra persona guardó cambios mientras editabas. Recargá la página antes de volver a guardar.')
        amount = cleaned.get('amount')
        if (
            amount and amount >= LARGE_AMOUNT[self.currency] and amount != self.artwork.grant_approved_amount
            and not cleaned.get('confirm_large_amount')
        ):
            self.add_error('confirm_large_amount', 'Confirmá el monto aprobado antes de guardar.')
        return cleaned


class ArtworkGrantItemReviewForm(NormalizedNewlinesMixin, forms.ModelForm):
    class Meta:
        model = ArtworkGrantItem
        fields = ('review_status', 'review_notes')
        widgets = {'review_notes': forms.Textarea(attrs={'rows': 3})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.widget.attrs.setdefault('class', 'form-select' if isinstance(field.widget, forms.Select) else 'form-control')

    def clean(self):
        cleaned = super().clean()
        if cleaned.get('review_status') == ArtworkGrantItem.ReviewStatus.REJECTED and not cleaned.get('review_notes'):
            self.add_error('review_notes', 'Explicá qué necesita corregirse para rechazar el ítem.')
        return cleaned


class MultipleImageInput(forms.ClearableFileInput):
    allow_multiple_selected = True


class MultipleImageField(forms.ImageField):
    widget = MultipleImageInput

    def clean(self, data, initial=None):
        files = data if isinstance(data, (list, tuple)) else [data]
        if not any(files):
            if self.required:
                raise forms.ValidationError('Seleccioná al menos una foto.')
            return []
        clean_one = super().clean
        return [clean_one(file, initial) for file in files if file]


class MultipleFileField(forms.FileField):
    widget = MultipleImageInput

    def clean(self, data, initial=None):
        files = data if isinstance(data, (list, tuple)) else [data]
        if not any(files):
            if self.required:
                raise forms.ValidationError('Seleccioná al menos un archivo.')
            return []
        clean_one = super().clean
        return [clean_one(file, initial) for file in files if file]


class ArtworkFileUploadForm(InvalidFieldsMixin, forms.Form):
    """Archivos de la propuesta: imágenes, PDF o videos."""

    ALLOWED_EXTENSIONS = (*ArtworkFile.IMAGE_EXTENSIONS, *ArtworkFile.VIDEO_EXTENSIONS, '.pdf')
    MAX_FILE_BYTES = 20 * 1024 * 1024
    MAX_FILES_PER_UPLOAD = 10
    MAX_FILES_PER_ARTWORK = 30

    files = MultipleFileField(label='Archivos')

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['files'].widget.attrs.update({
            'class': 'form-control', 'accept': 'image/*,video/*,application/pdf',
        })

    @classmethod
    def upload_error(cls, uploads):
        """Por qué no se pueden subir estos archivos, dados como (nombre, bytes); None si se puede.

        Lo usan el formulario y la subida directa a S3, que sólo conoce nombre y tamaño.
        """
        if len(uploads) > cls.MAX_FILES_PER_UPLOAD:
            return f'Podés subir hasta {cls.MAX_FILES_PER_UPLOAD} archivos por vez.'
        for name, size in uploads:
            if not name.lower().endswith(cls.ALLOWED_EXTENSIONS):
                return f'“{name}” no es una imagen, un PDF ni un video.'
            if size > cls.MAX_FILE_BYTES:
                return f'“{name}” pesa más de 20 MB.'
            if size < 1:
                return f'“{name}” está vacío.'
        return None

    def clean_files(self):
        files = self.cleaned_data['files']
        error = self.upload_error([(upload.name, upload.size) for upload in files])
        if error:
            raise forms.ValidationError(error)
        return files


# La galería junta el proceso y la instalación terminada; la propuesta va en Detalles
# y las fotos de rendición, en la pantalla de la beca.
GALLERY_STAGES = (ArtworkPhoto.Stage.PROCESS, ArtworkPhoto.Stage.FINAL)


class ArtworkPhotoUploadForm(InvalidFieldsMixin, forms.Form):
    images = MultipleImageField(label='Fotos')
    stage = forms.ChoiceField(
        choices=[(stage.value, stage.label) for stage in GALLERY_STAGES], label='Etapa',
    )
    caption = forms.CharField(required=False, widget=forms.Textarea(attrs={'rows': 4}), label='Descripción o crédito')
    publication_authorized = forms.BooleanField(
        required=False,
        label='Autorizo a Fuego Austral a publicar estas fotos en el archivo de la instalación',
    )

    def __init__(self, *args, stages=GALLERY_STAGES, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['stage'].choices = [(stage.value, stage.label) for stage in stages]
        if len(stages) == 1:
            # Una sola etapa posible (por ejemplo, las fotos de rendición): no hay nada para elegir.
            self.fields['stage'].initial = stages[0].value
            self.fields['stage'].widget = forms.HiddenInput()
        for field in self.fields.values():
            if isinstance(field.widget, forms.CheckboxInput):
                field.widget.attrs.setdefault('role', 'switch')
            field.widget.attrs.setdefault('class', 'form-check-input' if isinstance(field.widget, forms.CheckboxInput) else ('form-select' if isinstance(field.widget, forms.Select) else 'form-control'))
        self.fields['images'].widget.attrs.update({'accept': 'image/*', 'data-image-preview': 'true'})

    def clean_images(self):
        images = self.cleaned_data['images']
        if len(images) > 10:
            raise forms.ValidationError('Podés subir hasta 10 fotos por vez.')
        if any(image.size > 10 * 1024 * 1024 for image in images):
            raise forms.ValidationError('Cada foto puede pesar hasta 10 MB.')
        return images


class ArtworkCheckoutPhotoUploadForm(InvalidFieldsMixin, forms.Form):
    images = MultipleImageField(label='Fotos de checkout')
    caption = forms.CharField(required=False, widget=forms.Textarea(attrs={'rows': 4}), label='Detalle')

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.widget.attrs.setdefault('class', 'form-select' if isinstance(field.widget, forms.Select) else 'form-control')
        self.fields['images'].widget.attrs.update({'accept': 'image/*', 'data-image-preview': 'true'})

    def clean_images(self):
        images = self.cleaned_data['images']
        if len(images) > 10:
            raise forms.ValidationError('Podés subir hasta 10 fotos por vez.')
        if any(image.size > 10 * 1024 * 1024 for image in images):
            raise forms.ValidationError('Cada foto puede pesar hasta 10 MB.')
        return images


class ArtworkTeamBenefitsForm(InvalidFieldsMixin, forms.Form):
    """Ingreso anticipado y late checkout de cada persona del equipo (GrupoMiembro), con las reglas de Mis grupos."""

    def __init__(self, *args, artwork, members, ticket_holders, **kwargs):
        super().__init__(*args, **kwargs)
        self.group = artwork.operations_group
        self.event = artwork.event
        self.members = members
        limit = self.event.ingreso_anticipado_limite_carga
        self.early_closed = bool(limit and timezone.now() > limit)
        date_attrs = {'type': 'date', 'class': 'form-control'}
        if self.group.ingreso_anticipado_desde:
            date_attrs['min'] = timezone.localtime(self.group.ingreso_anticipado_desde).date().isoformat()
        date_attrs['max'] = timezone.localtime(self.event.start).date().isoformat()
        for member in members:
            name = person_name(member.user)
            member.has_ticket = member.user_id in ticket_holders
            self.fields[f'early_{member.pk}'] = forms.DateField(
                required=False, label=f'Ingreso anticipado de {name}', initial=member.ingreso_anticipado_fecha,
                widget=forms.DateInput(attrs=dict(date_attrs), format='%Y-%m-%d'),
                disabled=not member.has_ticket or self.early_closed,
            )
            self.fields[f'late_{member.pk}'] = forms.BooleanField(
                required=False, label=f'Late checkout de {name}', initial=member.late_checkout,
                widget=forms.CheckboxInput(attrs={'class': 'form-check-input', 'role': 'switch'}),
                disabled=not member.has_ticket,
            )
            member.early_field = self[f'early_{member.pk}']
            member.late_field = self[f'late_{member.pk}']

    def clean(self):
        cleaned = super().clean()
        start = timezone.localtime(self.event.start).date()
        desde = self.group.ingreso_anticipado_desde and timezone.localtime(self.group.ingreso_anticipado_desde).date()
        early_count = late_count = 0
        for member in self.members:
            early = cleaned.get(f'early_{member.pk}')
            if early and desde and early < desde:
                self.add_error(f'early_{member.pk}', f'Elegí una fecha desde el {desde:%d/%m}.')
            if early and early > start:
                self.add_error(f'early_{member.pk}', f'Elegí una fecha hasta el {start:%d/%m}, cuando empieza el evento.')
            early_count += bool(early)
            late_count += bool(cleaned.get(f'late_{member.pk}'))
        if early_count > self.group.ingreso_anticipado_amount:
            self.add_error(None, f'Esta propuesta tiene {self.group.ingreso_anticipado_amount} cupos de ingreso anticipado.')
        if late_count > self.group.late_checkout_amount:
            self.add_error(None, f'Esta propuesta tiene {self.group.late_checkout_amount} cupos de late checkout.')
        return cleaned

    def save(self):
        for member in self.members:
            early_field, late_field = self.fields[f'early_{member.pk}'], self.fields[f'late_{member.pk}']
            if not early_field.disabled:
                member.ingreso_anticipado_fecha = self.cleaned_data[f'early_{member.pk}']
                member.ingreso_anticipado = bool(member.ingreso_anticipado_fecha)
            if not late_field.disabled:
                member.late_checkout = self.cleaned_data[f'late_{member.pk}']
            member.save()


class ArtworkTeamAddForm(NormalizedNewlinesMixin, forms.Form):
    identifier = forms.CharField(
        max_length=254, label='Email o DNI',
        help_text='La persona necesita una cuenta en Fuego Austral.',
        widget=forms.TextInput(attrs={
            'class': 'form-control', 'autocomplete': 'off', 'autocapitalize': 'none', 'spellcheck': 'false',
            'placeholder': 'persona@ejemplo.com',
        }),
    )

    def __init__(self, *args, artwork, **kwargs):
        super().__init__(*args, **kwargs)
        self.artwork = artwork
        self.user = None

    def clean_identifier(self):
        from allauth.account.models import EmailAddress

        identifier = self.cleaned_data['identifier'].strip()
        user = User.objects.filter(email__iexact=identifier).first()
        if not user:
            address = EmailAddress.objects.select_related('user').filter(email__iexact=identifier).first()
            user = address.user if address else None
        document = identifier.replace('.', '').replace(' ', '')
        if not user and document.isdigit():
            user = User.objects.filter(profile__document_number__in=(identifier, document)).first()
        if not user:
            raise forms.ValidationError(
                'No encontramos una cuenta con ese email o DNI. Pedile que se registre en Fuego Austral y volvé a sumarla.'
            )
        if self.artwork.is_team_member(user):
            raise forms.ValidationError('Esa persona ya es parte del equipo de la propuesta.')
        self.user = user
        return identifier


class ArtworkProviderForm(InvalidFieldsMixin, forms.ModelForm):
    class Meta:
        model = ArtworkProvider
        fields = (
            'company_name', 'contact_first_name', 'contact_last_name', 'email', 'phone',
            'service_description', 'for_entry', 'early_entry_at', 'early_exit_at',
            'for_exit', 'dismantling_entry_at', 'dismantling_exit_at',
        )
        widgets = {
            'phone': forms.TextInput(attrs={'type': 'tel'}),
            'service_description': forms.Textarea(attrs={'rows': 5}),
            'early_entry_at': forms.DateTimeInput(attrs={'type': 'datetime-local'}, format='%Y-%m-%dT%H:%M'),
            'early_exit_at': forms.DateTimeInput(attrs={'type': 'datetime-local'}, format='%Y-%m-%dT%H:%M'),
            'dismantling_entry_at': forms.DateTimeInput(attrs={'type': 'datetime-local'}, format='%Y-%m-%dT%H:%M'),
            'dismantling_exit_at': forms.DateTimeInput(attrs={'type': 'datetime-local'}, format='%Y-%m-%dT%H:%M'),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            if isinstance(field.widget, forms.CheckboxInput):
                field.widget.attrs.setdefault('role', 'switch')
            field.widget.attrs.setdefault('class', 'form-check-input' if isinstance(field.widget, forms.CheckboxInput) else ('form-select' if isinstance(field.widget, forms.Select) else 'form-control'))

    def clean(self):
        cleaned = super().clean()
        if not cleaned.get('for_entry') and not cleaned.get('for_exit'):
            self.add_error(None, 'Elegí si el proveedor participa del ingreso, de la salida o de ambos.')
        if not cleaned.get('for_entry'):
            cleaned['early_entry_at'] = cleaned['early_exit_at'] = None
        else:
            if not cleaned.get('early_entry_at'):
                self.add_error('early_entry_at', 'Indicá cuándo entra al predio.')
            if not cleaned.get('early_exit_at'):
                self.add_error('early_exit_at', 'Indicá cuándo sale del predio.')
            if cleaned.get('early_entry_at') and cleaned.get('early_exit_at') and cleaned['early_exit_at'] < cleaned['early_entry_at']:
                self.add_error('early_exit_at', 'La salida no puede ser anterior a la entrada.')
        if not cleaned.get('for_exit'):
            cleaned['dismantling_entry_at'] = cleaned['dismantling_exit_at'] = None
        else:
            if not cleaned.get('dismantling_entry_at'):
                self.add_error('dismantling_entry_at', 'Indicá cuándo entra para el desarme.')
            if not cleaned.get('dismantling_exit_at'):
                self.add_error('dismantling_exit_at', 'Indicá cuándo sale definitivamente.')
            if cleaned.get('dismantling_entry_at') and cleaned.get('dismantling_exit_at') and cleaned['dismantling_exit_at'] < cleaned['dismantling_entry_at']:
                self.add_error('dismantling_exit_at', 'La salida no puede ser anterior a la entrada.')
        if cleaned.get('for_entry') and cleaned.get('for_exit') and cleaned.get('early_exit_at') and cleaned.get('dismantling_entry_at') and cleaned['dismantling_entry_at'] < cleaned['early_exit_at']:
            self.add_error('dismantling_entry_at', 'El desarme no puede comenzar antes de que termine el ingreso anticipado.')
        return cleaned


class ArtworkProviderVehicleForm(InvalidFieldsMixin, forms.ModelForm):
    class Meta:
        model = ArtworkProviderVehicle
        fields = (
            'vehicle_type', 'plate', 'make_model', 'driver_name',
            'driver_document_type', 'driver_document_number', 'notes',
        )
        widgets = {'notes': forms.Textarea(attrs={'rows': 4})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.widget.attrs.setdefault('class', 'form-select' if isinstance(field.widget, forms.Select) else 'form-control')

    def clean_plate(self):
        return self.cleaned_data['plate'].replace(' ', '').upper()


class ArtworkReviewForm(InvalidFieldsMixin, forms.ModelForm):
    """Lo que registra ESTAFA. Las becas las gestiona otro equipo y no pasan por acá."""
    FORM_ID = 'estafa-review'
    expected_updated_at = forms.CharField(widget=forms.HiddenInput, required=False)

    class Meta:
        model = Artwork
        fields = (
            'checkin_arrived_at', 'checkin_art_at', 'checkin_placed',
            'checkin_placement_changed', 'checkin_placement_change_notes',
            'understanding_letter_physical_received',
            'understanding_letter_physical_received_at',
            'understanding_letter_physical_custodian', 'understanding_letter_physical_notes',
            'understanding_letter_physical_waiver', 'understanding_letter_physical_waiver_reason',
            'checkout_team_responsible', 'checkout_verified_at', 'checkout_staff_notes',
            'benefit_status', 'benefit_notes',
        )
        widgets = {
            'checkin_arrived_at': forms.DateTimeInput(attrs={'type': 'datetime-local'}, format='%Y-%m-%dT%H:%M'),
            'checkin_art_at': forms.DateTimeInput(attrs={'type': 'datetime-local'}, format='%Y-%m-%dT%H:%M'),
            'checkin_placement_change_notes': forms.Textarea(attrs={'rows': 4}),
            'review_feedback': forms.Textarea(attrs={'rows': 5}),
            'checkout_verified_at': forms.DateTimeInput(attrs={'type': 'datetime-local'}, format='%Y-%m-%dT%H:%M'),
            'checkout_staff_notes': forms.Textarea(attrs={'rows': 4}),
            'benefit_notes': forms.Textarea(attrs={'rows': 4}),
            'understanding_letter_physical_notes': forms.Textarea(attrs={'rows': 4}),
            'understanding_letter_physical_received_at': forms.DateInput(attrs={'type': 'date'}, format='%Y-%m-%d'),
        }

    def __init__(self, *args, can_manage=True, read_only=False, **kwargs):
        super().__init__(*args, **kwargs)
        if read_only:
            # Becas y MAD leen lo que registró ESTAFA, sin cambiarlo.
            for field in self.fields.values():
                field.disabled = True
        if not can_manage:
            allowed = {
                'checkin_arrived_at', 'checkin_art_at', 'checkin_placed',
                'checkin_placement_changed', 'checkin_placement_change_notes',
                'checkout_verified_at', 'checkout_staff_notes',
                'understanding_letter_physical_received', 'understanding_letter_physical_received_at',
                'understanding_letter_physical_custodian',
                'understanding_letter_physical_notes', 'understanding_letter_physical_waiver',
                'understanding_letter_physical_waiver_reason',
            }
            for name in tuple(self.fields):
                if name not in allowed and name != 'expected_updated_at':
                    self.fields.pop(name)
        self.fields['expected_updated_at'].initial = self.instance.updated_at.isoformat() if self.instance.pk else ''
        if self.instance.pk:
            if 'checkout_team_responsible' in self.fields:
                _limit_to_team(self.fields['checkout_team_responsible'], self.instance)
        for field in self.fields.values():
            if isinstance(field.widget, forms.CheckboxInput):
                field.widget.attrs.setdefault('class', 'form-check-input')
                field.widget.attrs.setdefault('role', 'switch')
            field.widget.attrs.setdefault('class', 'form-select' if isinstance(field.widget, forms.Select) else 'form-control')
            # Los campos viven en la sección que les corresponde, fuera del <form>.
            field.widget.attrs['form'] = self.FORM_ID

    def clean(self):
        cleaned = super().clean()
        if self.instance.pk and self.is_bound:
            expected = cleaned.get('expected_updated_at')
            if not expected or expected != self.instance.updated_at.isoformat():
                self.add_error(None, 'Otra coordinación modificó esta propuesta. Recargá la página antes de guardar.')
        if cleaned.get('checkout_verified_at') and not self.instance.checkout_completed:
            self.add_error('checkout_verified_at', 'Esperá la solicitud de checkout del equipo de la propuesta.')
        if cleaned.get('understanding_letter_physical_received') and not (
            cleaned.get('understanding_letter_physical_custodian')
            or cleaned.get('understanding_letter_physical_notes')
        ):
            self.add_error('understanding_letter_physical_notes', 'Indicá quién tiene la copia física o dónde está guardada.')
        if 'understanding_letter_physical_received_at' in self.fields:
            # Al marcarla como recibida, la fecha es hoy salvo que ESTAFA indique otra.
            if not cleaned.get('understanding_letter_physical_received'):
                cleaned['understanding_letter_physical_received_at'] = None
            elif not cleaned.get('understanding_letter_physical_received_at'):
                cleaned['understanding_letter_physical_received_at'] = timezone.localdate()
        if cleaned.get('understanding_letter_physical_waiver') and not cleaned.get('understanding_letter_physical_waiver_reason'):
            self.add_error('understanding_letter_physical_waiver_reason', 'Indicá por qué corresponde la excepción por distancia a CABA.')
        return cleaned


class EstafaNotificationPreferenceForm(NormalizedNewlinesMixin, forms.ModelForm):
    """En el perfil: qué emails de las obras recibe una persona de ESTAFA, Becas o MAD.

    Sólo aparecen las opciones de los equipos de la persona; las demás conservan su valor.
    """

    TEAM_FIELDS = {
        ESTAFA_SLUG: ('new_artworks', 'assigned_changes', 'all_changes', 'grant_updates'),
        BECAS_SLUG: ('becas_new_applications', 'becas_changes'),
        MAD_SLUG: ('mad_new_artworks', 'mad_changes'),
    }

    class Meta:
        model = EstafaNotificationPreference
        fields = (
            'new_artworks', 'assigned_changes', 'all_changes', 'grant_updates',
            'becas_new_applications', 'becas_changes', 'mad_new_artworks', 'mad_changes',
        )

    def __init__(self, *args, teams=(ESTAFA_SLUG,), **kwargs):
        super().__init__(*args, **kwargs)
        self.team_slugs = [slug for slug, _name in ART_TEAMS if slug in teams]
        allowed = {name for slug in self.team_slugs for name in self.TEAM_FIELDS[slug]}
        for name in list(self.fields):
            if name not in allowed:
                del self.fields[name]
            else:
                self.fields[name].widget.attrs['class'] = 'form-check-input'

    @property
    def title(self):
        names = art_team_names(self.team_slugs)
        return names[0] if len(names) == 1 else 'Arte'

    @property
    def groups(self):
        """Las opciones agrupadas por equipo, para mostrarlas con su título."""
        names = dict(ART_TEAMS)
        return [(names[slug], [self[name] for name in self.TEAM_FIELDS[slug]]) for slug in self.team_slugs]



class BulkTeamMessageForm(NormalizedNewlinesMixin, forms.Form):
    """Un mismo mensaje para el equipo de cada propuesta filtrada."""

    subject = forms.CharField(
        label='Asunto', max_length=150,
        widget=forms.TextInput(attrs={'class': 'form-control', 'autocomplete': 'off'}),
    )
    message = forms.CharField(
        label='Mensaje', max_length=20000,
        widget=forms.Textarea(attrs={'class': 'form-control', 'rows': 10, 'data-rich-editor': 'true'}),
        help_text='Podés usar negrita, cursiva, listas, links y botones.',
    )
    confirm = forms.BooleanField(
        required=True, widget=forms.CheckboxInput(attrs={'class': 'form-check-input'}),
        error_messages={'required': 'Confirmá el envío.'},
    )
    count = forms.IntegerField(widget=forms.HiddenInput)
    batch = forms.UUIDField(widget=forms.HiddenInput)

    def clean_subject(self):
        return ' '.join(self.cleaned_data['subject'].split())

    def clean_message(self):
        # El HTML del editor no se usa tal cual: queda sólo el formato permitido.
        raw = self.cleaned_data['message']
        if '<' not in raw:
            # Sin el editor llega texto simple: cada línea en blanco separa un párrafo.
            raw = ''.join(
                '<p>{}</p>'.format('<br>'.join(escape(line) for line in block.splitlines()))
                for block in re.split(r'\n\s*\n', raw.replace('\r\n', '\n').strip()) if block.strip()
            )
        message = richtext.sanitize(raw)
        if not richtext.to_text(message):
            raise forms.ValidationError('Escribí el mensaje.')
        return message
