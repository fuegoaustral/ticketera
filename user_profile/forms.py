import re

from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import PasswordChangeForm
from django.conf import settings
from django_ckeditor_5.widgets import CKEditor5Widget
from events.models import Event, EventRequest, EventRequestTicketType
from tickets.models import TicketType, NewTicket, Order
from .models import Profile
from twilio.rest import Client
from twilio.base.exceptions import TwilioException

# API Gateway + Lambda reject bodies over ~6MB (and base64-encode them, so the
# real limit is closer to 4.5MB). Phone photos routinely exceed that.
MAX_EVENT_REQUEST_BANNER_BYTES = 2 * 1024 * 1024
MAX_EVENT_REQUEST_DESCRIPTION_CHARS = 100_000
DATA_IMAGE_RE = re.compile(r'data:image/', re.IGNORECASE)

User = get_user_model()


class CajaEmitirBonoForm(forms.Form):
    """Formulario para emitir bonos desde caja"""
    
    PAYMENT_METHODS = [
        ('efectivo', 'Efectivo'),
        ('transferencia', 'Transferencia'),
        ('transferencia_internacional', 'Transferencia Internacional'),
    ]
    
    ticket_type = forms.ModelChoiceField(
        queryset=TicketType.objects.none(),
        label="Tipo de Bono",
        required=False,  # Hacer opcional para el nuevo sistema
        widget=forms.Select(attrs={'class': 'form-select'})
    )
    
    quantity = forms.IntegerField(
        label="Cantidad",
        min_value=1,
        max_value=10,
        initial=1,
        required=False,  # Hacer opcional para el nuevo sistema
        widget=forms.NumberInput(attrs={'class': 'form-control'})
    )
    
    payment_method = forms.ChoiceField(
        choices=PAYMENT_METHODS,
        label="Forma de Pago",
        widget=forms.Select(attrs={'class': 'form-select'})
    )
    
    email = forms.EmailField(
        label="Email (Opcional)",
        required=False,
        widget=forms.EmailInput(attrs={'class': 'form-control', 'placeholder': 'usuario@ejemplo.com'})
    )
    
    mark_as_used = forms.BooleanField(
        label="Marcar como usada (venta en puerta)",
        required=False,
        widget=forms.CheckboxInput(attrs={'class': 'form-check-input'})
    )
    
    def __init__(self, event, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Filtrar tipos de ticket solo para este evento y que estén marcados para mostrar en caja
        # Si show_in_caja=True, ignorar las fechas desde y hasta y el ticket_count
        from django.utils import timezone
        from django.db.models import Q
        
        # Filter ticket types for caja - ignore date filters and ticket_count when show_in_caja=True
        caja_ticket_types = TicketType.objects.filter(
            event=event, 
            show_in_caja=True
        ).order_by('cardinality', 'name')
        
        self.fields['ticket_type'].queryset = caja_ticket_types
    
    def clean_email(self):
        email = self.cleaned_data.get('email')
        # No validamos si el usuario ya tiene bonos aquí
        # La lógica de owner vs holder se maneja en la vista
        return email
    
    def clean_quantity(self):
        quantity = self.cleaned_data.get('quantity')
        if quantity and quantity > 10:
            raise forms.ValidationError("No se pueden emitir más de 10 bonos a la vez.")
        return quantity
    
    def clean(self):
        cleaned_data = super().clean()
        ticket_type = cleaned_data.get('ticket_type')
        quantity = cleaned_data.get('quantity')
        
        # Verificar que al menos uno de los sistemas tenga datos
        # (esto se validará en la vista con los datos POST)
        return cleaned_data


class ProfileStep1Form(forms.ModelForm):
    """Formulario para el paso 1 del perfil"""
    first_name = forms.CharField(max_length=30, widget=forms.TextInput(attrs={'class': 'form-control'}))
    last_name = forms.CharField(max_length=30, widget=forms.TextInput(attrs={'class': 'form-control'}))
    
    class Meta:
        model = Profile
        fields = ['nickname', 'document_type', 'document_number']
        help_texts = {'nickname': 'Así te van a ver en los equipos de Fuego Austral.'}
        widgets = {
            'nickname': forms.TextInput(attrs={'class': 'form-control', 'autocomplete': 'nickname', 'aria-describedby': 'id_nickname_helptext'}),
            'document_type': forms.Select(attrs={'class': 'form-select'}),
            'document_number': forms.TextInput(attrs={'class': 'form-control'}),
        }
    
    def __init__(self, *args, **kwargs):
        self.user = kwargs.pop('user', None)
        super().__init__(*args, **kwargs)
        if self.user:
            self.fields['first_name'].initial = self.user.first_name
            self.fields['last_name'].initial = self.user.last_name
    
    def save(self, commit=True):
        profile = super().save(commit=False)
        if self.user:
            self.user.first_name = self.cleaned_data['first_name']
            self.user.last_name = self.cleaned_data['last_name']
            if commit:
                self.user.save()
        if commit:
            profile.save()
        return profile


class ProfileStep2Form(forms.ModelForm):
    """Formulario para el paso 2 del perfil"""
    code = forms.CharField(
        max_length=6,
        required=False,
        widget=forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Ingresa el código'}),
        label='Código de verificación'
    )
    
    class Meta:
        model = Profile
        fields = ['phone']
        widgets = {
            'phone': forms.TextInput(attrs={'class': 'form-control'}),
        }
    
    def __init__(self, *args, **kwargs):
        self.code_sent = kwargs.pop('code_sent', False)
        super().__init__(*args, **kwargs)
        
        # Only show code field if code was sent
        if not self.code_sent:
            self.fields.pop('code', None)
    
    def send_verification_code(self):
        """Send SMS verification code using Twilio"""
        if not self.instance.phone:
            raise ValueError("Phone number is required")
        
        # Check if phone verification is mocked
        if getattr(settings, 'MOCK_PHONE_VERIFICATION', False):
            # In mock mode, just return a mock verification object
            import logging
            logger = logging.getLogger(__name__)
            logger.info(f"MOCK MODE: SMS verification code would be sent to {self.instance.phone}")
            return type('MockVerification', (), {'status': 'pending'})()
        
        try:
            client = Client(settings.TWILIO_ACCOUNT_SID, settings.TWILIO_AUTH_TOKEN)
            verification = client.verify.v2.services(settings.TWILIO_VERIFY_SERVICE_SID) \
                .verifications \
                .create(to=self.instance.phone, channel='sms')
            return verification
        except TwilioException as e:
            raise Exception(f"Error sending verification code: {str(e)}")
    
    def verify_code(self):
        """Verify SMS code using Twilio"""
        code = self.cleaned_data.get('code')
        if not code:
            return False
        
        # Check if phone verification is mocked
        if getattr(settings, 'MOCK_PHONE_VERIFICATION', False):
            # In mock mode, accept any 6-digit code
            import logging
            logger = logging.getLogger(__name__)
            logger.info(f"MOCK MODE: Verifying code {code} for {self.instance.phone}")
            return len(code) == 6 and code.isdigit()
        
        try:
            client = Client(settings.TWILIO_ACCOUNT_SID, settings.TWILIO_AUTH_TOKEN)
            verification_check = client.verify.v2.services(settings.TWILIO_VERIFY_SERVICE_SID) \
                .verification_checks \
                .create(to=self.instance.phone, code=code)
            return verification_check.status == 'approved'
        except TwilioException as e:
            raise Exception(f"Error verifying code: {str(e)}")


class VolunteeringForm(forms.ModelForm):
    """Formulario para voluntariado"""
    class Meta:
        model = NewTicket
        fields = ['volunteer_ranger', 'volunteer_transmutator', 'volunteer_umpalumpa',
                  'volunteer_caos_armado', 'volunteer_caos_desarme', 'volunteer_mad']
        widgets = {
            'volunteer_ranger': forms.CheckboxInput(attrs={'class': 'form-check-input'}),
            'volunteer_transmutator': forms.CheckboxInput(attrs={'class': 'form-check-input'}),
            'volunteer_umpalumpa': forms.CheckboxInput(attrs={'class': 'form-check-input'}),
            'volunteer_caos_armado': forms.CheckboxInput(attrs={'class': 'form-check-input', 'role': 'switch'}),
            'volunteer_caos_desarme': forms.CheckboxInput(attrs={'class': 'form-check-input', 'role': 'switch'}),
            'volunteer_mad': forms.CheckboxInput(attrs={'class': 'form-check-input'}),
        }

    def clean(self):
        cleaned_data = super().clean()
        if cleaned_data.get('volunteer_umpalumpa'):
            if not cleaned_data.get('volunteer_caos_armado') and not cleaned_data.get('volunteer_caos_desarme'):
                self.add_error('volunteer_umpalumpa', 'Elegí si querés sumarte al Armado, al Desarme o a ambos.')
        else:
            # Sin CAOS no tiene sentido guardar Armado/Desarme
            cleaned_data['volunteer_caos_armado'] = False
            cleaned_data['volunteer_caos_desarme'] = False
        return cleaned_data


class ProfileUpdateForm(forms.ModelForm):
    """Formulario para actualizar perfil (nombre, documento). Teléfono se actualiza en la sección separada con verificación SMS."""
    first_name = forms.CharField(max_length=30, widget=forms.TextInput(attrs={'class': 'form-control'}))
    last_name = forms.CharField(max_length=30, widget=forms.TextInput(attrs={'class': 'form-control'}))
    
    class Meta:
        model = Profile
        fields = ['nickname', 'document_type', 'document_number']
        help_texts = {'nickname': 'Así te van a ver en los equipos de Fuego Austral.'}
        widgets = {
            'nickname': forms.TextInput(attrs={'class': 'form-control', 'autocomplete': 'nickname', 'aria-describedby': 'id_nickname_helptext'}),
            'document_type': forms.Select(attrs={'class': 'form-select'}),
            'document_number': forms.TextInput(attrs={'class': 'form-control'}),
        }
    
    def __init__(self, *args, **kwargs):
        self.user = kwargs.pop('user', None)
        super().__init__(*args, **kwargs)
        if self.user:
            self.fields['first_name'].initial = self.user.first_name
            self.fields['last_name'].initial = self.user.last_name
    
    def save(self, commit=True):
        profile = super().save(commit=False)
        if self.user:
            self.user.first_name = self.cleaned_data['first_name']
            self.user.last_name = self.cleaned_data['last_name']
            if commit:
                self.user.save()
        if commit:
            profile.save()
        return profile


class CustomPasswordChangeForm(forms.Form):
    """Formulario personalizado para cambio de contraseña"""
    password1 = forms.CharField(
        label="Nueva Contraseña",
        widget=forms.PasswordInput(attrs={'class': 'form-control', 'placeholder': 'Nueva contraseña'}),
        help_text="Su contraseña debe contener por lo menos 8 caracteres."
    )
    password2 = forms.CharField(
        label="Confirmar Nueva Contraseña",
        widget=forms.PasswordInput(attrs={'class': 'form-control', 'placeholder': 'Confirmar nueva contraseña'})
    )
    
    def __init__(self, user, *args, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)
    
    def clean_password2(self):
        password1 = self.cleaned_data.get('password1')
        password2 = self.cleaned_data.get('password2')
        if password1 and password2:
            if password1 != password2:
                raise forms.ValidationError("Las contraseñas no coinciden.")
        return password2
    
    def clean_password1(self):
        password1 = self.cleaned_data.get('password1')
        if password1:
            # Validar que la contraseña cumple con los requisitos
            if len(password1) < 8:
                raise forms.ValidationError("La contraseña debe tener al menos 8 caracteres.")
        return password1
    
    def save(self):
        password = self.cleaned_data['password1']
        self.user.set_password(password)
        self.user.save()
        return self.user


class AddEmailForm(forms.Form):
    """Formulario para agregar email"""
    email = forms.EmailField(
        label="Nuevo Email",
        widget=forms.EmailInput(attrs={'class': 'form-control'})
    )


class PhoneUpdateForm(forms.ModelForm):
    """Formulario para actualizar teléfono"""
    code = forms.CharField(
        max_length=6,
        required=False,
        widget=forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Ingresa el código'}),
        label='Código de verificación'
    )
    
    class Meta:
        model = Profile
        fields = ['phone']
        widgets = {
            'phone': forms.TextInput(attrs={'class': 'form-control'}),
        }
    
    def __init__(self, *args, **kwargs):
        self.code_sent = kwargs.pop('code_sent', False)
        super().__init__(*args, **kwargs)
        
        # Only show code field if code was sent
        if not self.code_sent:
            self.fields.pop('code', None)
    
    def send_verification_code(self):
        """Send SMS verification code using Twilio"""
        phone = self.cleaned_data.get('phone')
        if not phone:
            raise ValueError("Phone number is required")
        
        # Check if phone verification is mocked
        if getattr(settings, 'MOCK_PHONE_VERIFICATION', False):
            # In mock mode, just return a mock verification object
            import logging
            logger = logging.getLogger(__name__)
            logger.info(f"MOCK MODE: SMS verification code would be sent to {phone}")
            return type('MockVerification', (), {'status': 'pending'})()
        
        try:
            client = Client(settings.TWILIO_ACCOUNT_SID, settings.TWILIO_AUTH_TOKEN)
            verification = client.verify.v2.services(settings.TWILIO_VERIFY_SERVICE_SID) \
                .verifications \
                .create(to=phone, channel='sms')
            return verification
        except TwilioException as e:
            raise Exception(f"Error sending verification code: {str(e)}")
    
    def verify_code(self):
        """Verify SMS code using Twilio"""
        code = self.cleaned_data.get('code')
        phone = self.cleaned_data.get('phone')
        if not code or not phone:
            return False
        
        # Check if phone verification is mocked
        if getattr(settings, 'MOCK_PHONE_VERIFICATION', False):
            # In mock mode, accept any 6-digit code
            import logging
            logger = logging.getLogger(__name__)
            logger.info(f"MOCK MODE: Verifying code {code} for {phone}")
            return len(code) == 6 and code.isdigit()
        
        try:
            client = Client(settings.TWILIO_ACCOUNT_SID, settings.TWILIO_AUTH_TOKEN)
            verification_check = client.verify.v2.services(settings.TWILIO_VERIFY_SERVICE_SID) \
                .verification_checks \
                .create(to=phone, code=code)
            return verification_check.status == 'approved'
        except TwilioException as e:
            raise Exception(f"Error verifying code: {str(e)}")


class EventRequestForm(forms.ModelForm):
    max_tickets = forms.IntegerField(
        label='Cantidad máxima de entradas',
        min_value=1,
        initial=300,
        required=False,
        help_text='Cupo total del evento. Al aprobar, cada tipo de entrada tendrá este mismo stock.',
        widget=forms.NumberInput(attrs={'class': 'form-control', 'min': '1', 'placeholder': '300'}),
    )

    class Meta:
        model = EventRequest
        fields = [
            'name', 'description', 'start', 'end',
            'header_image', 'location', 'location_url', 'max_tickets',
        ]
        widgets = {
            'name': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Nombre del evento'}),
            'description': CKEditor5Widget(config_name='event_request'),
            'start': forms.DateTimeInput(attrs={'type': 'datetime-local', 'class': 'form-control'}),
            'end': forms.DateTimeInput(attrs={'type': 'datetime-local', 'class': 'form-control'}),
            'header_image': forms.ClearableFileInput(attrs={
                'class': 'form-control',
                'accept': 'image/jpeg,image/png,image/webp,image/gif,image/*',
            }),
            'location': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Dirección del evento'}),
            'location_url': forms.URLInput(attrs={
                'class': 'form-control',
                'placeholder': 'https://maps.google.com/... (opcional)',
            }),
        }
        labels = {
            'name': 'Nombre',
            'description': 'Descripción',
            'start': 'Fecha y hora de inicio',
            'end': 'Fecha y hora de fin',
            'header_image': 'Banner',
            'location': 'Dirección',
            'location_url': 'Link de Google Maps (opcional)',
        }
        help_texts = {
            'header_image': (
                'Resolución recomendada: 1666 × 500 px. '
                'La imagen se optimiza en el navegador (máx. 2 MB).'
            ),
            'description': 'Texto e hipervínculos. No incrustes imágenes acá: usá el campo Banner.',
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not self.is_bound:
            self.fields['location'].initial = 'Paz Soldán 5150, CABA'
            self.fields['location_url'].initial = 'https://maps.app.goo.gl/BUDpcUhFYLKC64Sx6'

    def clean_max_tickets(self):
        value = self.cleaned_data.get('max_tickets')
        if value in (None, ''):
            return EventRequest._meta.get_field('max_tickets').default
        return value

    def clean_header_image(self):
        image = self.cleaned_data.get('header_image')
        if image and getattr(image, 'size', 0) > MAX_EVENT_REQUEST_BANNER_BYTES:
            raise forms.ValidationError(
                'El banner pesa demasiado (máximo 2 MB). '
                'Usá un JPEG o PNG más chico; el formulario lo comprime al subirlo.'
            )
        return image

    def clean_description(self):
        description = self.cleaned_data.get('description') or ''
        if DATA_IMAGE_RE.search(description):
            raise forms.ValidationError(
                'No se pueden incrustar imágenes en la descripción. '
                'Subí el banner en el campo Banner.'
            )
        if len(description) > MAX_EVENT_REQUEST_DESCRIPTION_CHARS:
            raise forms.ValidationError('La descripción es demasiado larga.')
        return description

    def clean_end(self):
        end = self.cleaned_data.get('end')
        start = self.cleaned_data.get('start')
        if not end:
            raise forms.ValidationError('La fecha de fin es obligatoria.')
        if start and end <= start:
            raise forms.ValidationError('La fecha de fin debe ser posterior al inicio.')
        return end


class EventRequestTicketTypeForm(forms.ModelForm):
    class Meta:
        model = EventRequestTicketType
        fields = ['name', 'description', 'price']
        widgets = {
            'name': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Ej: General'}),
            'description': forms.TextInput(attrs={
                'class': 'form-control',
                'placeholder': 'Descripción (opcional)',
            }),
            'price': forms.NumberInput(attrs={'class': 'form-control', 'step': '0.01', 'min': '0'}),
        }
        labels = {
            'name': 'Nombre',
            'description': 'Descripción (opcional)',
            'price': 'Precio',
        }


EventRequestTicketTypeFormSet = forms.inlineformset_factory(
    EventRequest,
    EventRequestTicketType,
    form=EventRequestTicketTypeForm,
    extra=1,
    min_num=1,
    validate_min=True,
    can_delete=True,
)