from decimal import Decimal
from io import StringIO
from unittest.mock import patch

from django.contrib.auth.models import Group, User
from django.core import mail
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import IntegrityError
from django.test import RequestFactory, TestCase
from rest_framework import status
from rest_framework.test import APIClient

from . import services as services_module
from .backends import CustomOIDCBackend
from .models import Cliente, Usuario
from .oidc import provider_logout_url
from .services import enviar_credenciales_por_correo


def _usuario_con_rol(username, rol=None, **kwargs):
    """Usuario de Django con un rol de negocio (grupo), para probar permisos
    sin depender de un login real por Keycloak."""
    user = User.objects.create_user(username, **kwargs)
    if rol:
        grupo, _ = Group.objects.get_or_create(name=rol)
        user.groups.add(grupo)
    return user


def cliente_valido(**overrides):
    datos = dict(
        nombre='Comercial Guaraní',
        documento='80012345-6',
        tipo='JURIDICA',
        razon_social='Comercial Guaraní S.A.',
        categoria=Cliente.CATEGORIA_MAYORISTA,
        preferencia_tipo_cambio=Cliente.PREFERENCIA_PREFERENCIAL,
    )
    datos.update(overrides)
    return datos


class ClienteModelTests(TestCase):
    """E4-124: pruebas del modelo Cliente (creación y validaciones)."""

    def test_creacion_basica_con_defaults(self):
        cliente = Cliente.objects.create(
            nombre='Juan Pérez',
            documento='1234567',
            tipo='FISICA',
        )
        self.assertEqual(cliente.categoria, Cliente.CATEGORIA_MINORISTA)
        self.assertEqual(
            cliente.preferencia_tipo_cambio, Cliente.PREFERENCIA_ESTANDAR
        )
        self.assertEqual(cliente.limite_por_operacion, Decimal('100000.00'))
        self.assertEqual(cliente.frecuencia_transacciones, 0)
        self.assertTrue(cliente.estado)
        self.assertIsNotNone(cliente.fecha_creacion)
        self.assertEqual(str(cliente), 'Juan Pérez')

    def test_documento_unico(self):
        Cliente.objects.create(**cliente_valido())
        with self.assertRaises(IntegrityError):
            Cliente.objects.create(**cliente_valido(nombre='Otro'))

    def test_limite_por_operacion_segun_categoria(self):
        """Minorista 100.000 Gs, Mayorista 1.000.000 Gs y VIP sin límite."""
        esperado = {
            Cliente.CATEGORIA_MINORISTA: Decimal('100000.00'),
            Cliente.CATEGORIA_MAYORISTA: Decimal('1000000.00'),
            Cliente.CATEGORIA_VIP: None,
        }
        for categoria, limite in esperado.items():
            with self.subTest(categoria=categoria):
                self.assertEqual(Cliente(categoria=categoria).limite_por_operacion, limite)

    def test_clean_rechaza_frecuencia_negativa(self):
        cliente = Cliente(**cliente_valido(frecuencia_transacciones=-5))
        with self.assertRaises(ValidationError) as ctx:
            cliente.full_clean()
        self.assertIn('frecuencia_transacciones', ctx.exception.message_dict)

    def test_clean_exige_razon_social_para_juridica(self):
        cliente = Cliente(**cliente_valido(razon_social=''))
        with self.assertRaises(ValidationError) as ctx:
            cliente.full_clean()
        self.assertIn('razon_social', ctx.exception.message_dict)

    def test_clean_permite_fisica_sin_razon_social(self):
        cliente = Cliente(
            **cliente_valido(tipo='FISICA', razon_social='', nombre='Ana')
        )
        cliente.full_clean()  # no debe levantar

    def test_categoria_invalida_es_rechazada(self):
        cliente = Cliente(**cliente_valido(categoria='PLATINO'))
        with self.assertRaises(ValidationError):
            cliente.full_clean()

    def test_asociar_y_desasociar_usuario(self):
        cliente = Cliente.objects.create(**cliente_valido())
        usuario = Usuario.objects.create(
            username='operador1',
            email='operador1@example.com',
            nombres='Op',
            apellidos='Uno',
            telefono='0981000000',
            direccion='Asunción',
        )
        cliente.asociar_usuario(usuario)
        self.assertIn(usuario, cliente.usuarios.all())
        self.assertIn(cliente, usuario.clientes.all())
        cliente.desasociar_usuario(usuario)
        self.assertNotIn(usuario, cliente.usuarios.all())

    def test_helpers_de_segmentacion(self):
        cliente = Cliente.objects.create(**cliente_valido())
        cliente.actualizar_categoria(Cliente.CATEGORIA_VIP)
        cliente.establecer_frecuencia(3)
        cliente.refresh_from_db()
        self.assertEqual(cliente.categoria, Cliente.CATEGORIA_VIP)
        self.assertIsNone(cliente.limite_por_operacion)
        self.assertEqual(cliente.frecuencia_transacciones, 3)


class ClienteAPITests(TestCase):
    """E4-125: CRUD completo de Clientes sobre /api/usuarios/clientes/."""

    def setUp(self):
        self.client = APIClient()
        self.client.force_authenticate(user=_usuario_con_rol('admin_cliente', rol='administrador'))
        self.url = '/api/usuarios/clientes/'

    def test_crear_cliente(self):
        resp = self.client.post(self.url, cliente_valido(), format='json')
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED, resp.data)
        self.assertEqual(Cliente.objects.count(), 1)
        self.assertEqual(resp.data['categoria'], Cliente.CATEGORIA_MAYORISTA)
        self.assertEqual(resp.data['limite_por_operacion'], Decimal('1000000.00'))

    def test_crear_cliente_juridica_sin_razon_social_falla(self):
        resp = self.client.post(
            self.url, cliente_valido(razon_social=''), format='json'
        )
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('razon_social', resp.data)

    def test_el_limite_no_se_carga_a_mano_lo_fija_la_categoria(self):
        resp = self.client.post(
            self.url,
            cliente_valido(categoria=Cliente.CATEGORIA_MINORISTA, limite_por_operacion='5.00'),
            format='json',
        )
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED, resp.data)
        self.assertEqual(resp.data['limite_por_operacion'], Decimal('100000.00'))

    def test_listar_clientes(self):
        Cliente.objects.create(**cliente_valido())
        Cliente.objects.create(
            **cliente_valido(nombre='Otra', documento='999', tipo='FISICA',
                             razon_social='')
        )
        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(resp.data['count'], 2)

    def test_filtrar_por_categoria(self):
        Cliente.objects.create(**cliente_valido())
        Cliente.objects.create(
            **cliente_valido(nombre='Mino', documento='111', tipo='FISICA',
                             razon_social='', categoria=Cliente.CATEGORIA_MINORISTA)
        )
        resp = self.client.get(self.url, {'categoria': Cliente.CATEGORIA_MINORISTA})
        self.assertEqual(resp.data['count'], 1)
        self.assertEqual(resp.data['results'][0]['nombre'], 'Mino')

    def test_ver_detalle(self):
        cliente = Cliente.objects.create(**cliente_valido())
        resp = self.client.get(f'{self.url}{cliente.pk}/')
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(resp.data['documento'], '80012345-6')

    def test_editar_cliente(self):
        cliente = Cliente.objects.create(**cliente_valido())
        resp = self.client.patch(
            f'{self.url}{cliente.pk}/',
            {'categoria': Cliente.CATEGORIA_VIP},
            format='json',
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
        cliente.refresh_from_db()
        self.assertEqual(cliente.categoria, Cliente.CATEGORIA_VIP)
        self.assertIsNone(cliente.limite_por_operacion)  # VIP: sin límite

    def test_eliminar_cliente(self):
        cliente = Cliente.objects.create(**cliente_valido())
        resp = self.client.delete(f'{self.url}{cliente.pk}/')
        self.assertEqual(resp.status_code, status.HTTP_204_NO_CONTENT)
        self.assertEqual(Cliente.objects.count(), 0)

    def test_crear_cliente_con_usuarios_asociados(self):
        usuario = Usuario.objects.create(
            username='operador2',
            email='operador2@example.com',
            nombres='Op',
            apellidos='Dos',
            telefono='0981000001',
            direccion='Asunción',
        )
        payload = cliente_valido(usuarios=[usuario.pk])
        resp = self.client.post(self.url, payload, format='json')
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED, resp.data)
        cliente = Cliente.objects.get(pk=resp.data['id'])
        self.assertIn(usuario, cliente.usuarios.all())


class CustomOIDCBackendTests(TestCase):
    """E4-120: el backend OIDC sincroniza perfil, roles y acceso al admin
    desde los claims de Keycloak."""

    def setUp(self):
        self.backend = CustomOIDCBackend()

    def _user(self, **kw):
        defaults = dict(username='u1', email='u1@example.com')
        defaults.update(kw)
        return User.objects.create_user(**defaults)

    def test_sincroniza_perfil_basico(self):
        user = self._user()
        claims = {
            'given_name': 'Ana', 'family_name': 'García',
            'email': 'ana@example.com', 'preferred_username': 'ana',
        }
        self.backend._sync_user_profile(user, claims)
        user.refresh_from_db()
        self.assertEqual(user.first_name, 'Ana')
        self.assertEqual(user.last_name, 'García')
        self.assertEqual(user.email, 'ana@example.com')
        self.assertEqual(user.username, 'ana')

    def test_roles_de_keycloak_se_reflejan_en_grupos(self):
        user = self._user()
        self.backend._sync_user_profile(user, {'roles': ['cajero', 'analista']})
        self.assertEqual(
            sorted(user.groups.values_list('name', flat=True)),
            ['analista', 'cajero'],
        )

    def test_rol_admin_otorga_acceso_al_panel(self):
        user = self._user()
        self.backend._sync_user_profile(user, {'roles': ['administrador']})
        user.refresh_from_db()
        self.assertTrue(user.is_staff)
        self.assertTrue(user.is_superuser)

    def test_sin_rol_admin_no_hay_acceso_al_panel(self):
        user = self._user(is_staff=True, is_superuser=True)
        self.backend._sync_user_profile(user, {'roles': ['cajero']})
        user.refresh_from_db()
        self.assertFalse(user.is_staff)
        self.assertFalse(user.is_superuser)

    def test_revocacion_de_rol_se_refleja(self):
        user = self._user()
        user.groups.add(Group.objects.create(name='cajero'))
        self.backend._sync_user_profile(user, {'roles': ['analista']})
        self.assertEqual(
            list(user.groups.values_list('name', flat=True)), ['analista']
        )

    def test_roles_internos_de_keycloak_se_ignoran(self):
        user = self._user()
        self.backend._sync_user_profile(user, {'roles': [
            'offline_access', 'uma_authorization',
            'default-roles-globalexchange', 'cajero',
        ]})
        self.assertEqual(
            list(user.groups.values_list('name', flat=True)), ['cajero']
        )

    def test_sin_claim_de_roles_no_toca_grupos(self):
        user = self._user()
        user.groups.add(Group.objects.create(name='manual'))
        self.backend._sync_user_profile(user, {'given_name': 'X'})
        self.assertEqual(
            list(user.groups.values_list('name', flat=True)), ['manual']
        )


class ProviderLogoutUrlTests(TestCase):
    """E4-120: la URL de logout apunta a Keycloak para cerrar la sesión SSO."""

    def setUp(self):
        self.rf = RequestFactory()

    def _request(self, session=None):
        req = self.rf.get('/')  # host por defecto: testserver
        req.session = session or {}
        return req

    def test_incluye_id_token_hint_si_esta_en_sesion(self):
        url = provider_logout_url(self._request({'oidc_id_token': 'TOKEN123'}))
        self.assertIn('protocol/openid-connect/logout', url)
        self.assertIn('id_token_hint=TOKEN123', url)
        self.assertIn('post_logout_redirect_uri=', url)

    def test_usa_client_id_si_no_hay_id_token(self):
        url = provider_logout_url(self._request())
        self.assertIn('client_id=django-backend', url)
        self.assertNotIn('id_token_hint', url)


class AsignacionUsuariosClientesTests(TestCase):
    """RF42: endpoints dedicados de asignación usuario <-> cliente."""

    def setUp(self):
        self.client = APIClient()
        self.client.force_authenticate(user=_usuario_con_rol('admin_asignacion', rol='administrador'))
        self.cliente = Cliente.objects.create(**cliente_valido())
        self.usuario = Usuario.objects.create(
            username='op1', email='op1@example.com', nombres='Op', apellidos='Uno',
            telefono='0981000000', direccion='Asunción',
        )
        self.base = f'/api/usuarios/clientes/{self.cliente.pk}/'

    def test_asignar_usuario(self):
        r = self.client.post(
            f'{self.base}asignar-usuario/', {'usuario': self.usuario.pk}, format='json'
        )
        self.assertEqual(r.status_code, status.HTTP_200_OK, r.data)
        self.assertIn(self.usuario, self.cliente.usuarios.all())
        self.assertIn(self.usuario.pk, r.data['usuarios'])

    def test_asignar_usuario_inexistente_falla(self):
        r = self.client.post(
            f'{self.base}asignar-usuario/', {'usuario': 99999}, format='json'
        )
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)

    def test_asignar_sin_campo_usuario_falla(self):
        r = self.client.post(f'{self.base}asignar-usuario/', {}, format='json')
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)

    def test_asignar_es_idempotente(self):
        for _ in range(2):
            r = self.client.post(
                f'{self.base}asignar-usuario/', {'usuario': self.usuario.pk}, format='json'
            )
            self.assertEqual(r.status_code, status.HTTP_200_OK)
        self.assertEqual(self.cliente.usuarios.count(), 1)

    def test_desasignar_usuario(self):
        self.cliente.asociar_usuario(self.usuario)
        r = self.client.post(
            f'{self.base}desasignar-usuario/', {'usuario': self.usuario.pk}, format='json'
        )
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        self.assertNotIn(self.usuario, self.cliente.usuarios.all())

    def test_listar_usuarios_asignados(self):
        self.cliente.asociar_usuario(self.usuario)
        r = self.client.get(f'{self.base}usuarios/')
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        self.assertEqual(len(r.data), 1)
        self.assertEqual(r.data[0]['username'], 'op1')


class AltaUsuarioPorAdminTests(TestCase):
    """RF1-RF3: alta de usuario por el administrador (crear_usuario_keycloak)."""

    def test_enviar_credenciales_por_correo(self):
        enviar_credenciales_por_correo('nuevo@example.com', 'nuevo', 'Secreta-123!')
        self.assertEqual(len(mail.outbox), 1)
        msg = mail.outbox[0]
        self.assertEqual(msg.to, ['nuevo@example.com'])
        self.assertIn('Secreta-123!', msg.body)
        self.assertIn('nuevo', msg.body)

    @patch('apps.usuarios.services.create_user_in_keycloak')
    def test_comando_crea_en_keycloak_y_envia_correo(self, mock_create):
        mock_create.return_value = {
            'user_id': 'abc-123', 'username': 'jperez', 'email': 'jperez@example.com',
            'role': 'cajero', 'generated_password': 'Rnd-Pass-9!',
        }
        call_command(
            'crear_usuario_keycloak', 'jperez', 'jperez@example.com',
            '--rol', 'cajero', '--nombre', 'Juan', stdout=StringIO(),
        )
        mock_create.assert_called_once()
        _, kwargs = mock_create.call_args
        self.assertEqual(kwargs['username'], 'jperez')
        self.assertEqual(kwargs['role_name'], 'cajero')
        self.assertEqual(kwargs['first_name'], 'Juan')
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('Rnd-Pass-9!', mail.outbox[0].body)

    @patch('apps.usuarios.services.create_user_in_keycloak')
    def test_comando_no_email_no_envia(self, mock_create):
        mock_create.return_value = {
            'user_id': 'x', 'username': 'u', 'email': 'u@example.com',
            'role': 'cajero', 'generated_password': 'p',
        }
        call_command(
            'crear_usuario_keycloak', 'u', 'u@example.com', '--no-email',
            stdout=StringIO(),
        )
        self.assertEqual(len(mail.outbox), 0)


class PuenteUsuarioNegocioTests(TestCase):
    """RF43: el backend OIDC crea un Usuario (negocio) espejando al User de auth."""

    def setUp(self):
        self.backend = CustomOIDCBackend()

    def test_sync_crea_usuario_negocio(self):
        user = User.objects.create_user('jperez', 'jperez@example.com')
        self.backend._sync_user_profile(user, {
            'given_name': 'Juan', 'family_name': 'Pérez',
            'email': 'jperez@example.com', 'preferred_username': 'jperez',
        })
        usuario = Usuario.objects.get(username='jperez')
        self.assertEqual(usuario.email, 'jperez@example.com')
        self.assertEqual(usuario.nombres, 'Juan')

    def test_sync_no_pisa_telefono_ni_direccion(self):
        Usuario.objects.create(
            username='ana', email='ana@example.com', nombres='Ana', apellidos='G',
            telefono='0981123456', direccion='Asunción',
        )
        user = User.objects.create_user('ana', 'ana@example.com')
        self.backend._sync_user_profile(user, {
            'given_name': 'Ana María', 'family_name': 'González',
            'email': 'ana@example.com', 'preferred_username': 'ana',
        })
        usuario = Usuario.objects.get(username='ana')
        self.assertEqual(usuario.nombres, 'Ana María')
        self.assertEqual(usuario.telefono, '0981123456')
        self.assertEqual(usuario.direccion, 'Asunción')


class SelectorClienteActivoTests(TestCase):
    """RF43: selección del cliente activo en la sesión."""

    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create_user('op', 'op@example.com')
        self.usuario = Usuario.objects.create(
            username='op', email='op@example.com', nombres='Op', apellidos='Uno',
        )
        self.c1 = Cliente.objects.create(nombre='Cliente Uno', documento='C1', tipo='FISICA')
        self.c2 = Cliente.objects.create(nombre='Cliente Dos', documento='C2', tipo='FISICA')
        self.inactivo = Cliente.objects.create(
            nombre='Inactivo', documento='C3', tipo='FISICA', estado=False,
        )
        self.usuario.clientes.add(self.c1, self.c2, self.inactivo)
        self.client.force_authenticate(user=self.user)

    def test_mis_clientes_lista_solo_activos_asociados(self):
        resp = self.client.get('/api/usuarios/mis-clientes/')
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        nombres = {c['nombre'] for c in resp.data['clientes']}
        self.assertEqual(nombres, {'Cliente Uno', 'Cliente Dos'})

    def test_seleccionar_cliente_activo(self):
        resp = self.client.post('/api/usuarios/cliente-activo/', {'cliente': self.c2.pk}, format='json')
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(resp.data['nombre'], 'Cliente Dos')
        # persiste en la sesión
        self.assertEqual(self.client.get('/api/usuarios/cliente-activo/').data['id'], self.c2.pk)

    def test_no_puede_elegir_cliente_no_asociado(self):
        ajeno = Cliente.objects.create(nombre='Ajeno', documento='C9', tipo='FISICA')
        resp = self.client.post('/api/usuarios/cliente-activo/', {'cliente': ajeno.pk}, format='json')
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)

    def test_auto_selecciona_si_hay_uno_solo(self):
        self.usuario.clientes.set([self.c1])
        resp = self.client.get('/api/usuarios/cliente-activo/')
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(resp.data['id'], self.c1.pk)

    def test_sin_cliente_activo_devuelve_404(self):
        resp = self.client.get('/api/usuarios/cliente-activo/')
        self.assertEqual(resp.status_code, status.HTTP_404_NOT_FOUND)

    def test_formulario_del_menu_cambia_el_cliente(self):
        self.client.force_login(self.user)
        self.client.post('/api/usuarios/seleccionar-cliente/', {'cliente': self.c2.pk})
        resp = self.client.get('/api/usuarios/')
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(resp.context['cliente_activo'], self.c2)

    def test_endpoints_requieren_login(self):
        self.client.force_authenticate(user=None)
        self.assertEqual(
            self.client.get('/api/usuarios/mis-clientes/').status_code,
            status.HTTP_403_FORBIDDEN,
        )


class GestionRolesTests(TestCase):
    """RF46/RF48: pantalla de administración de roles (solo para el rol
    'administrador', reflejado como is_staff por CustomOIDCBackend)."""

    def setUp(self):
        self.admin = User.objects.create_user('admin_demo', 'admin@example.com', is_staff=True)
        self.no_admin = User.objects.create_user('cliente_demo', 'cliente@example.com')

    @patch('apps.usuarios.services.listar_usuarios_con_roles')
    def test_accesible_para_administrador(self, mock_listar):
        mock_listar.return_value = [
            {'id': '1', 'username': 'analista_demo', 'email': 'a@example.com', 'rol': 'analista'},
        ]
        self.client.force_login(self.admin)
        resp = self.client.get('/api/usuarios/roles/')
        self.assertEqual(resp.status_code, 200)
        self.assertTemplateUsed(resp, 'usuarios/gestion_roles.html')
        self.assertEqual(resp.context['usuarios'][0]['username'], 'analista_demo')

    def test_prohibido_para_no_administrador(self):
        self.client.force_login(self.no_admin)
        resp = self.client.get('/api/usuarios/roles/')
        self.assertEqual(resp.status_code, 403)

    def test_requiere_login(self):
        resp = self.client.get('/api/usuarios/roles/')
        self.assertEqual(resp.status_code, 302)  # redirige al login

    @patch('apps.usuarios.services.asignar_rol_negocio')
    def test_asignar_rol_llama_al_servicio(self, mock_asignar):
        self.client.force_login(self.admin)
        resp = self.client.post('/api/usuarios/roles/asignar/', {
            'username': 'analista_demo', 'rol': 'analista',
        })
        self.assertRedirects(resp, '/api/usuarios/roles/', fetch_redirect_response=False)
        mock_asignar.assert_called_once_with('analista_demo', 'analista')

    @patch('apps.usuarios.services.asignar_rol_negocio')
    def test_asignar_rol_ignora_rol_invalido(self, mock_asignar):
        self.client.force_login(self.admin)
        self.client.post('/api/usuarios/roles/asignar/', {
            'username': 'analista_demo', 'rol': 'super-hacker',
        })
        mock_asignar.assert_not_called()

    @patch('apps.usuarios.services.asignar_rol_negocio')
    def test_asignar_rol_prohibido_para_no_administrador(self, mock_asignar):
        self.client.force_login(self.no_admin)
        resp = self.client.post('/api/usuarios/roles/asignar/', {
            'username': 'analista_demo', 'rol': 'analista',
        })
        self.assertEqual(resp.status_code, 403)
        mock_asignar.assert_not_called()

    def test_administrador_bloquea_y_desbloquea_perfil_de_negocio(self):
        perfil = Usuario.objects.create(
            username='cliente_bloqueable',
            email='bloqueable@example.com',
            nombres='Cliente',
            apellidos='Demo',
            telefono='0981000000',
            direccion='Asunción',
        )
        self.client.force_login(self.admin)

        bloqueado = self.client.post(
            '/api/usuarios/roles/cliente_bloqueable/bloqueo/',
            {'bloqueado': 'true'},
        )
        perfil.refresh_from_db()
        self.assertRedirects(
            bloqueado,
            '/api/usuarios/roles/',
            fetch_redirect_response=False,
        )
        self.assertTrue(perfil.bloqueado)

        self.client.post(
            '/api/usuarios/roles/cliente_bloqueable/bloqueo/',
            {'bloqueado': 'false'},
        )
        perfil.refresh_from_db()
        self.assertFalse(perfil.bloqueado)

    def test_no_administrador_no_puede_bloquear_perfil(self):
        Usuario.objects.create(
            username='cliente_protegido',
            email='protegido@example.com',
            nombres='Cliente',
            apellidos='Demo',
            telefono='0981000000',
            direccion='Asunción',
        )
        self.client.force_login(self.no_admin)

        respuesta = self.client.post(
            '/api/usuarios/roles/cliente_protegido/bloqueo/',
            {'bloqueado': 'true'},
        )

        self.assertEqual(respuesta.status_code, 403)
        self.assertFalse(Usuario.objects.get(username='cliente_protegido').bloqueado)


class AsignarRolNegocioServiceTests(TestCase):
    """Pruebas unitarias de la lógica de apps.usuarios.services.asignar_rol_negocio
    y listar_usuarios_con_roles, contra un KeycloakAdmin simulado."""

    def test_rol_invalido_lanza_value_error(self):
        with self.assertRaises(ValueError):
            services_module.asignar_rol_negocio('quien-sea', 'no-existe')

    @patch('apps.usuarios.services._keycloak_admin')
    def test_usuario_inexistente_lanza_value_error(self, mock_admin_factory):
        mock_admin = mock_admin_factory.return_value
        mock_admin.get_user_id.return_value = None
        with self.assertRaises(ValueError):
            services_module.asignar_rol_negocio('fantasma', 'analista')

    @patch('apps.usuarios.services._keycloak_admin')
    def test_quita_el_rol_anterior_y_asigna_el_nuevo(self, mock_admin_factory):
        mock_admin = mock_admin_factory.return_value
        mock_admin.get_user_id.return_value = 'uid-1'
        mock_admin.get_realm_roles_of_user.return_value = [
            {'name': 'analista', 'id': 'r-analista'},
            {'name': 'default-roles-globalexchange', 'id': 'r-default'},
        ]
        mock_admin.get_realm_role.return_value = {'name': 'administrador', 'id': 'r-admin'}

        resultado = services_module.asignar_rol_negocio('juan', 'administrador')

        self.assertEqual(resultado, 'administrador')
        mock_admin.delete_realm_roles_of_user.assert_called_once_with(
            user_id='uid-1', roles=[{'name': 'analista', 'id': 'r-analista'}],
        )
        mock_admin.assign_realm_roles.assert_called_once_with(
            user_id='uid-1', roles=[{'name': 'administrador', 'id': 'r-admin'}],
        )

    @patch('apps.usuarios.services._keycloak_admin')
    def test_no_reasigna_si_ya_tiene_ese_rol(self, mock_admin_factory):
        mock_admin = mock_admin_factory.return_value
        mock_admin.get_user_id.return_value = 'uid-1'
        mock_admin.get_realm_roles_of_user.return_value = [
            {'name': 'analista', 'id': 'r-analista'},
        ]

        services_module.asignar_rol_negocio('juan', 'analista')

        mock_admin.delete_realm_roles_of_user.assert_not_called()
        mock_admin.assign_realm_roles.assert_not_called()

    @patch('apps.usuarios.services._keycloak_admin')
    def test_listar_usuarios_con_roles_detecta_el_rol_de_negocio(self, mock_admin_factory):
        mock_admin = mock_admin_factory.return_value
        mock_admin.get_users.return_value = [
            {'id': 'uid-1', 'username': 'juan', 'email': 'juan@example.com'},
            {'id': 'uid-2', 'username': 'ana', 'email': 'ana@example.com'},
        ]
        mock_admin.get_realm_roles_of_user.side_effect = [
            [{'name': 'default-roles-globalexchange'}, {'name': 'administrador'}],
            [{'name': 'offline_access'}],  # sin rol de negocio todavia
        ]

        usuarios = services_module.listar_usuarios_con_roles()

        por_username = {u['username']: u['rol'] for u in usuarios}
        self.assertEqual(por_username['juan'], 'administrador')
        self.assertIsNone(por_username['ana'])


class PermisosClienteTests(TestCase):
    """CRUD de Clientes: lectura para administrador/analista, escritura solo
    para administrador; usuario_final no tiene acceso."""

    def setUp(self):
        self.client = APIClient()
        self.cliente = Cliente.objects.create(**cliente_valido())
        self.url = '/api/usuarios/clientes/'

    def test_anonimo_no_tiene_acceso(self):
        self.assertEqual(self.client.get(self.url).status_code, status.HTTP_403_FORBIDDEN)

    def test_usuario_final_no_tiene_acceso(self):
        self.client.force_authenticate(user=_usuario_con_rol('final_cli', rol='usuario_final'))
        self.assertEqual(self.client.get(self.url).status_code, status.HTTP_403_FORBIDDEN)

    def test_analista_puede_leer_pero_no_escribir(self):
        self.client.force_authenticate(user=_usuario_con_rol('analista_cli', rol='analista'))
        self.assertEqual(self.client.get(self.url).status_code, status.HTTP_200_OK)
        resp = self.client.post(self.url, cliente_valido(documento='999'), format='json')
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)

    def test_administrador_puede_leer_y_escribir(self):
        self.client.force_authenticate(user=_usuario_con_rol('admin_cli', rol='administrador'))
        self.assertEqual(self.client.get(self.url).status_code, status.HTTP_200_OK)
        resp = self.client.post(self.url, cliente_valido(documento='999'), format='json')
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED, resp.data)


class MenuDinamicoPorRolTests(TestCase):
    """El menú principal muestra distintos accesos según el rol (pedido de
    la profesora en la revisión de Sprint 2)."""

    def test_usuario_final_no_ve_crud_de_divisas_ni_roles(self):
        self.client.force_login(_usuario_con_rol('final_menu', rol='usuario_final'))
        resp = self.client.get('/api/usuarios/')
        html = resp.content.decode()
        self.assertNotIn('CRUD de Monedas', html)
        self.assertNotIn('CRUD de Cotizaciones', html)
        self.assertNotIn('Administración de Roles', html)
        self.assertIn('Mis Medios de Pago', html)

    def test_analista_ve_crud_de_divisas_pero_no_roles(self):
        self.client.force_login(_usuario_con_rol('analista_menu', rol='analista'))
        resp = self.client.get('/api/usuarios/')
        html = resp.content.decode()
        self.assertIn('CRUD de Monedas', html)
        self.assertIn('CRUD de Cotizaciones', html)
        self.assertNotIn('Administración de Roles', html)

    def test_administrador_ve_todo(self):
        self.client.force_login(_usuario_con_rol('admin_menu', rol='administrador', is_staff=True))
        resp = self.client.get('/api/usuarios/')
        html = resp.content.decode()
        self.assertIn('CRUD de Monedas', html)
        self.assertIn('CRUD de Cotizaciones', html)
        self.assertIn('Administración de Roles', html)


class GestionClientesViewTests(TestCase):
    """Pantalla propia del CRUD de Clientes con asociación de usuarios
    (en vez de la API navegable)."""

    def setUp(self):
        self.cliente = Cliente.objects.create(**cliente_valido())
        self.usuario = Usuario.objects.create(
            username='op_gc', email='op_gc@example.com', nombres='Op', apellidos='GC',
        )
        self.url = '/api/usuarios/gestion/clientes/'

    def test_requiere_login(self):
        self.assertEqual(self.client.get(self.url).status_code, 302)

    def test_prohibido_para_usuario_final(self):
        self.client.force_login(_usuario_con_rol('final_gc', rol='usuario_final'))
        self.assertEqual(self.client.get(self.url).status_code, 403)

    def test_analista_ve_pero_no_puede_crear_ni_asociar(self):
        self.client.force_login(_usuario_con_rol('analista_gc', rol='analista'))
        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, cliente_valido()['nombre'])
        self.assertFalse(resp.context['puede_escribir'])

        # intenta crear igual, por las dudas: debe rechazarse con 403
        resp = self.client.post(self.url, cliente_valido(documento='999'))
        self.assertEqual(resp.status_code, 403)
        self.assertFalse(Cliente.objects.filter(documento='999').exists())

    def test_administrador_puede_crear_cliente(self):
        self.client.force_login(_usuario_con_rol('admin_gc', rol='administrador'))
        resp = self.client.post(self.url, cliente_valido(documento='999', nombre='Otro'))
        self.assertRedirects(resp, self.url)
        self.assertTrue(Cliente.objects.filter(documento='999').exists())

    def test_administrador_puede_asociar_y_desasociar_usuario(self):
        self.client.force_login(_usuario_con_rol('admin_gc2', rol='administrador'))
        asignar_url = f'/api/usuarios/gestion/clientes/{self.cliente.id}/asignar-usuario/'
        resp = self.client.post(asignar_url, {'usuario': self.usuario.id})
        self.assertRedirects(resp, self.url)
        self.assertIn(self.usuario, self.cliente.usuarios.all())

        desasignar_url = f'/api/usuarios/gestion/clientes/{self.cliente.id}/desasignar-usuario/{self.usuario.id}/'
        self.client.post(desasignar_url)
        self.assertNotIn(self.usuario, self.cliente.usuarios.all())

    def test_toggle(self):
        self.client.force_login(_usuario_con_rol('admin_gc3', rol='administrador'))
        self.client.post(f'/api/usuarios/gestion/clientes/{self.cliente.id}/toggle/')
        self.cliente.refresh_from_db()
        self.assertFalse(self.cliente.estado)


class ClienteEditarViewTests(TestCase):
    """Edición de un cliente existente desde la pantalla de gestión."""

    def setUp(self):
        self.cliente = Cliente.objects.create(**cliente_valido())
        self.url = f'/api/usuarios/gestion/clientes/{self.cliente.id}/editar/'

    def test_prohibido_para_analista(self):
        self.client.force_login(_usuario_con_rol('analista_ce', rol='analista'))
        self.assertEqual(self.client.get(self.url).status_code, 403)

    def test_administrador_ve_el_formulario_precargado(self):
        self.client.force_login(_usuario_con_rol('admin_ce', rol='administrador'))
        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, self.cliente.nombre)
        self.assertContains(resp, self.cliente.documento)

    def test_administrador_puede_editar(self):
        self.client.force_login(_usuario_con_rol('admin_ce2', rol='administrador'))
        datos = cliente_valido(
            nombre='Comercial Guaraní Renombrado',
            frecuencia_transacciones=7,
            documento=self.cliente.documento,  # mismo documento, no cambia
        )
        resp = self.client.post(self.url, datos)
        self.assertRedirects(resp, '/api/usuarios/gestion/clientes/')
        self.cliente.refresh_from_db()
        self.assertEqual(self.cliente.nombre, 'Comercial Guaraní Renombrado')
        self.assertEqual(self.cliente.frecuencia_transacciones, 7)

    def test_editar_no_borra_usuarios_asociados(self):
        usuario = Usuario.objects.create(
            username='op_ce', email='op_ce@example.com', nombres='Op', apellidos='CE',
        )
        self.cliente.asociar_usuario(usuario)
        self.client.force_login(_usuario_con_rol('admin_ce3', rol='administrador'))
        self.client.post(self.url, cliente_valido(documento=self.cliente.documento, nombre='Otro Nombre'))
        self.assertIn(usuario, self.cliente.usuarios.all())

    def test_no_permite_editar_a_juridica_sin_razon_social(self):
        self.client.force_login(_usuario_con_rol('admin_ce4', rol='administrador'))
        datos = cliente_valido(
            documento=self.cliente.documento, tipo='JURIDICA', razon_social='',
        )
        resp = self.client.post(self.url, datos)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'razón social')


class MiPerfilViewTests(TestCase):
    """RF9/RF10: cualquier usuario logueado edita sus propios datos
    personales; usuario y correo quedan bloqueados."""

    def setUp(self):
        self.url = '/api/usuarios/mi-perfil/'
        self.django_user = _usuario_con_rol('perfil_user', rol='usuario_final')
        self.perfil = Usuario.objects.create(
            username='perfil_user',
            email='perfil_user@example.com',
            nombres='Nombre Original',
            apellidos='Apellido Original',
            telefono='021000000',
            direccion='Dirección Original',
        )

    def test_requiere_login(self):
        self.assertEqual(self.client.get(self.url).status_code, 302)

    def test_get_muestra_los_datos_actuales(self):
        self.client.force_login(self.django_user)
        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Nombre Original')
        self.assertContains(resp, 'perfil_user@example.com')

    def test_muestra_link_para_cambiar_contrasena_en_keycloak(self):
        self.client.force_login(self.django_user)
        resp = self.client.get(self.url)
        self.assertIn('cambiar_password_url', resp.context)
        url = resp.context['cambiar_password_url']
        self.assertIn('/realms/', url)
        self.assertIn('/account/', url)
        self.assertContains(resp, 'Cambiar Contraseña')

    def test_analista_tambien_puede_actualizar_su_perfil(self):
        analista = _usuario_con_rol('perfil_analista', rol='analista')
        Usuario.objects.create(
            username='perfil_analista', email='perfil_analista@example.com',
            nombres='A', apellidos='B',
        )
        self.client.force_login(analista)
        resp = self.client.post(self.url, {
            'nombres': 'Analista Actualizado', 'apellidos': 'B', 'telefono': '', 'direccion': '',
        })
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'se actualizaron correctamente')

    def test_actualiza_nombres_apellidos_telefono_direccion(self):
        self.client.force_login(self.django_user)
        resp = self.client.post(self.url, {
            'nombres': 'Nombre Nuevo',
            'apellidos': 'Apellido Nuevo',
            'telefono': '0981123456',
            'direccion': 'Nueva Dirección 123',
        })
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'se actualizaron correctamente')
        self.perfil.refresh_from_db()
        self.assertEqual(self.perfil.nombres, 'Nombre Nuevo')
        self.assertEqual(self.perfil.apellidos, 'Apellido Nuevo')
        self.assertEqual(self.perfil.telefono, '0981123456')
        self.assertEqual(self.perfil.direccion, 'Nueva Dirección 123')

    def test_username_y_email_no_se_pueden_cambiar(self):
        self.client.force_login(self.django_user)
        self.client.post(self.url, {
            'nombres': 'Nombre Nuevo',
            'apellidos': 'Apellido Nuevo',
            'username': 'otro_username',
            'email': 'otro@example.com',
        })
        self.perfil.refresh_from_db()
        self.assertEqual(self.perfil.username, 'perfil_user')
        self.assertEqual(self.perfil.email, 'perfil_user@example.com')

    def test_nombres_vacio_es_rechazado(self):
        self.client.force_login(self.django_user)
        resp = self.client.post(self.url, {'nombres': '', 'apellidos': 'X'})
        self.assertEqual(resp.status_code, 200)
        self.perfil.refresh_from_db()
        self.assertEqual(self.perfil.nombres, 'Nombre Original')


class MonedasFavoritasE424Tests(TestCase):
    """Test de la tarea E4-24: Marcar monedas favoritas."""

    def setUp(self):
        self.url = '/api/usuarios/mi-perfil/'
        self.django_user = _usuario_con_rol('favoritos_user', rol='usuario_final')
        self.perfil = Usuario.objects.create(
            username='favoritos_user',
            email='favoritos_user@example.com',
            nombres='Fav',
            apellidos='User',
        )
        from apps.divisas.models import Moneda
        self.moneda_activa = Moneda.objects.create(codigo='USD', nombre='Dólar', estado=True)
        self.moneda_inactiva = Moneda.objects.create(codigo='XXX', nombre='Inactiva', estado=False)

    def test_agregar_y_persistir_monedas_favoritas(self):
        self.client.force_login(self.django_user)
        resp = self.client.post(self.url, {
            'actualizar_favoritos': '1',
            'monedas_favoritas': [self.moneda_activa.pk],
        })
        self.assertEqual(resp.status_code, 200)
        self.perfil.refresh_from_db()
        self.assertIn(self.moneda_activa, self.perfil.monedas_favoritas.all())

    def test_limit_choices_to_solo_permite_activas_en_modelo(self):
        self.perfil.monedas_favoritas.add(self.moneda_activa)
        self.assertIn(self.moneda_activa, self.perfil.monedas_favoritas.all())


class CambiarPasswordViewTests(TestCase):
    """RF9: cambio de la contraseña propia desde Mi Perfil, sin salir de la
    aplicación. La llamada real a Keycloak se mockea: la lógica de
    verificación ya se prueba por separado en CambiarPasswordServiceTests."""

    def setUp(self):
        self.url = '/api/usuarios/mi-perfil/cambiar-password/'
        self.django_user = _usuario_con_rol('cambiopass_user', rol='usuario_final')
        Usuario.objects.create(
            username='cambiopass_user', email='cambiopass_user@example.com',
            nombres='A', apellidos='B',
        )

    def test_requiere_login(self):
        self.assertEqual(self.client.post(self.url, {}).status_code, 302)

    def test_campos_vacios_son_rechazados(self):
        self.client.force_login(self.django_user)
        resp = self.client.post(self.url, {'password_actual': '', 'password_nueva': ''})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Completá tu contraseña actual')

    def test_confirmacion_no_coincide(self):
        self.client.force_login(self.django_user)
        resp = self.client.post(self.url, {
            'password_actual': 'actual123', 'password_nueva': 'nueva123', 'password_confirmacion': 'otra123',
        })
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'no coincide')

    @patch('apps.usuarios.views.services.cambiar_password')
    def test_password_actual_incorrecta(self, mock_cambiar):
        mock_cambiar.side_effect = services_module.PasswordActualIncorrecta()
        self.client.force_login(self.django_user)
        resp = self.client.post(self.url, {
            'password_actual': 'mala', 'password_nueva': 'nueva123', 'password_confirmacion': 'nueva123',
        })
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'contraseña actual es incorrecta')

    @patch('apps.usuarios.views.services.cambiar_password')
    def test_password_no_cumple_politica(self, mock_cambiar):
        mock_cambiar.side_effect = services_module.NoSePudoActualizarPassword('mensaje del realm')
        self.client.force_login(self.django_user)
        resp = self.client.post(self.url, {
            'password_actual': 'actual123', 'password_nueva': 'x', 'password_confirmacion': 'x',
        })
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'mensaje del realm')

    @patch('apps.usuarios.views.services.cambiar_password')
    def test_cambio_exitoso(self, mock_cambiar):
        self.client.force_login(self.django_user)
        resp = self.client.post(self.url, {
            'password_actual': 'actual123', 'password_nueva': 'nueva123', 'password_confirmacion': 'nueva123',
        })
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'se actualizó correctamente')
        mock_cambiar.assert_called_once_with('cambiopass_user', 'actual123', 'nueva123')


class CambiarPasswordServiceTests(TestCase):
    """Pruebas unitarias de apps.usuarios.services.cambiar_password contra
    un KeycloakOpenID/KeycloakAdmin simulados."""

    @patch('apps.usuarios.services._keycloak_openid')
    def test_password_actual_incorrecta_lanza_excepcion_propia(self, mock_openid_factory):
        from keycloak.exceptions import KeycloakAuthenticationError
        mock_openid_factory.return_value.token.side_effect = KeycloakAuthenticationError()
        with self.assertRaises(services_module.PasswordActualIncorrecta):
            services_module.cambiar_password('juan', 'mala', 'nueva123')

    @patch('apps.usuarios.services._keycloak_admin')
    @patch('apps.usuarios.services._keycloak_openid')
    def test_usuario_inexistente_lanza_excepcion_propia(self, mock_openid_factory, mock_admin_factory):
        mock_admin_factory.return_value.get_user_id.return_value = None
        with self.assertRaises(services_module.NoSePudoActualizarPassword):
            services_module.cambiar_password('fantasma', 'actual123', 'nueva123')

    @patch('apps.usuarios.services._keycloak_admin')
    @patch('apps.usuarios.services._keycloak_openid')
    def test_politica_de_password_rechazada(self, mock_openid_factory, mock_admin_factory):
        from keycloak.exceptions import KeycloakPutError
        mock_admin_factory.return_value.get_user_id.return_value = 'uid-1'
        mock_admin_factory.return_value.set_user_password.side_effect = KeycloakPutError()
        with self.assertRaises(services_module.NoSePudoActualizarPassword):
            services_module.cambiar_password('juan', 'actual123', 'x')

    @patch('apps.usuarios.services._keycloak_admin')
    @patch('apps.usuarios.services._keycloak_openid')
    def test_cambio_exitoso_llama_set_user_password(self, mock_openid_factory, mock_admin_factory):
        mock_admin_factory.return_value.get_user_id.return_value = 'uid-1'
        services_module.cambiar_password('juan', 'actual123', 'nueva123')
        mock_admin_factory.return_value.set_user_password.assert_called_once_with(
            'uid-1', 'nueva123', temporary=False,
        )


class SeedDatosDemoTests(TestCase):
    """El comando que deja el sistema listo para probar (lo usa
    scripts/levantar_sistema.sh): monedas con cotización, métodos de pago,
    clientes de distinta categoría y la asociación del usuario."""

    def test_carga_todo_lo_necesario_para_operar(self):
        from apps.divisas.models import Moneda, TasaCambio
        from apps.transacciones.models import MedioPagoCliente, MetodoPago

        call_command('seed_datos_demo', stdout=StringIO())

        # monedas con su cotización activa; el guaraní es la moneda local y no se cotiza
        self.assertEqual(Moneda.objects.count(), 4)
        for codigo in ('USD', 'EUR', 'BRL'):
            moneda = Moneda.objects.get(codigo=codigo)
            self.assertTrue(TasaCambio.objects.filter(moneda=moneda, estado=True).exists())
        self.assertFalse(TasaCambio.objects.filter(moneda__codigo='PYG').exists())

        # un método de cada tipo, incluida la tarjeta de crédito
        self.assertEqual(
            set(MetodoPago.objects.values_list('tipo', flat=True)),
            {tipo for tipo, _ in MetodoPago.TIPO_CHOICES},
        )

        # un cliente de cada categoría
        mayorista = Cliente.objects.get(nombre='Comercial Uno')
        self.assertEqual(mayorista.categoria, Cliente.CATEGORIA_MAYORISTA)
        self.assertEqual(mayorista.preferencia_tipo_cambio, Cliente.PREFERENCIA_MAYORISTA)
        self.assertEqual(
            Cliente.objects.get(nombre='Comercial Dos').categoria, Cliente.CATEGORIA_MINORISTA
        )
        self.assertEqual(
            Cliente.objects.get(nombre='Importadora Tres').categoria, Cliente.CATEGORIA_VIP
        )

        # el usuario queda asociado, con un medio de pago de cada tipo, y los
        # que no son efectivo respaldados por una cuenta suya en el banco
        usuario = Usuario.objects.get(username='cliente_demo')
        self.assertIn(mayorista, usuario.clientes.all())
        medios = MedioPagoCliente.objects.filter(cliente=mayorista, estado=True)
        self.assertEqual(medios.count(), 4)
        for medio in medios:
            self.assertIsNone(medio.validar_cuenta_banco(), medio.alias)
        tarjeta = medios.get(metodo_pago__tipo=MetodoPago.TIPO_TARJETA_CREDITO)
        self.assertEqual(tarjeta.disponible, Decimal('500000.00'))

    def test_es_idempotente(self):
        from apps.banco.models import CuentaBancaria
        from apps.divisas.models import Moneda
        from apps.transacciones.models import MedioPagoCliente

        call_command('seed_datos_demo', stdout=StringIO())
        call_command('seed_datos_demo', stdout=StringIO())

        self.assertEqual(Moneda.objects.count(), 4)
        self.assertEqual(Cliente.objects.count(), 3)
        self.assertEqual(Usuario.objects.filter(username='cliente_demo').count(), 1)
        self.assertEqual(MedioPagoCliente.objects.count(), 4)
        self.assertEqual(CuentaBancaria.objects.count(), 3)
        # el saldo inicial no se vuelve a acreditar
        self.assertEqual(CuentaBancaria.objects.get(numero='CA-1001').saldo, Decimal('5000000.00'))

    def test_permite_asociar_otro_usuario(self):
        call_command('seed_datos_demo', '--usuario', 'otro_demo', stdout=StringIO())
        usuario = Usuario.objects.get(username='otro_demo')
        self.assertIn(Cliente.objects.get(nombre='Comercial Uno'), usuario.clientes.all())

    def test_deja_la_caja_del_cajero_demo_cerrada_con_un_envio_de_fondos(self):
        from apps.caja.models import AsignacionCajero, Billete, Caja, EnvioFondos, StockBillete
        from apps.caja.utils_tests import abrir_demo

        call_command('seed_datos_demo', stdout=StringIO())

        cajero = Usuario.objects.get(username='cajero_demo')
        self.assertTrue(AsignacionCajero.objects.filter(usuario=cajero, estado=True).exists())
        caja = Caja.objects.get(cajero=cajero)
        # la caja no queda abierta ni con billetes: el administrador envía y el cajero cuenta
        self.assertEqual(caja.estado, 'CERRADA')
        self.assertIsNone(caja.fecha_apertura)
        self.assertFalse(StockBillete.objects.filter(caja=caja).exists())
        envio = caja.envios_fondos.get()
        self.assertEqual(envio.estado, EnvioFondos.ENVIADO)
        self.assertEqual(envio.enviado_por.username, 'admin_demo')

        # al contar el envío se abre la caja con un tipo de billete de cada denominación
        abrir_demo(caja)
        caja.refresh_from_db()
        self.assertEqual(caja.estado, 'ABIERTA')
        self.assertEqual(StockBillete.objects.filter(caja=caja).count(), Billete.objects.count())
        self.assertTrue(StockBillete.objects.filter(caja=caja, cantidad=10).exists())

    def test_la_caja_demo_funciona_para_operar_en_el_mostrador(self):
        """Con solo el seed ya se puede atender un cliente: está el guaraní, las
        denominaciones y el efectivo."""
        from apps.caja import services as caja_services
        from apps.caja.models import Caja
        from apps.caja.utils_tests import abrir_demo

        call_command('seed_datos_demo', stdout=StringIO())
        caja = Caja.objects.get(cajero__username='cajero_demo')
        abrir_demo(caja)
        transaccion = caja_services.registrar_operacion_presencial(
            caja=caja, usuario=caja.cajero, cliente=Cliente.objects.get(nombre='Comercial Uno'),
            tipo='COMPRA', moneda_codigo='USD', cantidad=Decimal('13'),
        )
        self.assertEqual(transaccion.estado, 'EXITOSA')

    def test_repetir_el_seed_no_vuelve_a_enviar_fondos_ni_reabre_la_caja(self):
        from apps.caja import services as caja_services
        from apps.caja.models import Caja, EnvioFondos, MovimientoBillete
        from apps.caja.utils_tests import abrir_demo

        call_command('seed_datos_demo', stdout=StringIO())
        call_command('seed_datos_demo', stdout=StringIO())
        self.assertEqual(EnvioFondos.objects.count(), 1)  # no manda otro envío

        caja = Caja.objects.get(cajero__username='cajero_demo')
        abrir_demo(caja)
        movimientos = MovimientoBillete.objects.count()
        call_command('seed_datos_demo', stdout=StringIO())
        self.assertEqual(MovimientoBillete.objects.count(), movimientos)  # no recarga
        self.assertEqual(EnvioFondos.objects.count(), 1)

        caja_services.cerrar_caja(caja, caja.cajero)
        call_command('seed_datos_demo', stdout=StringIO())
        caja.refresh_from_db()
        self.assertEqual(caja.estado, 'CERRADA')  # lo que pasó en la demo no se pisa
        self.assertEqual(EnvioFondos.objects.count(), 1)

    def test_operar_no_ofrece_el_guarani(self):
        from django.contrib.auth.models import Group

        call_command('seed_datos_demo', stdout=StringIO())
        user = User.objects.create_user('cliente_demo')
        user.groups.add(Group.objects.get_or_create(name='usuario_final')[0])
        self.client.force_login(user)
        resp = self.client.get('/api/transacciones/gestion/operar/')
        self.assertEqual(
            {m.codigo for m in resp.context['monedas']}, {'USD', 'EUR', 'BRL'}
        )
