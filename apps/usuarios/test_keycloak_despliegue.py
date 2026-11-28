"""Pruebas de la configuración de Keycloak para un despliegue en otra dirección
(Hito 8): con APP_PUBLIC_URL definida, la dirección pública se registra como URL
de retorno del login y del logout; sin ella, nada cambia respecto de desarrollo."""
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.test import SimpleTestCase, override_settings

from apps.usuarios.management.commands import (
    configure_keycloak_logout, configure_keycloak_realm,
)

PUBLICA = 'http://192.168.1.50'


def _keycloak_falso(clientes):
    """KeycloakAdmin simulado: el realm existe y trae los clientes dados."""
    admin = mock.MagicMock()
    admin.get_realms.return_value = [{'realm': 'master'}, {'realm': 'GlobalExchange'}]
    admin.get_realm.return_value = {'registrationAllowed': True}
    admin.get_clients.return_value = clientes
    return admin


def _correr(comando, admin, **opciones):
    ruta = f'apps.usuarios.management.commands.{comando}.KeycloakAdmin'
    with mock.patch(ruta, return_value=admin):
        call_command(comando, stdout=StringIO(), **opciones)


class UrlsDeRetornoTests(SimpleTestCase):
    @override_settings(APP_PUBLIC_URL='')
    def test_sin_url_publica_solo_quedan_las_de_desarrollo(self):
        self.assertEqual(
            configure_keycloak_realm.redirect_uris(),
            ['http://localhost:8000/*', 'http://127.0.0.1:8000/*'],
        )
        self.assertEqual(configure_keycloak_logout.uris_por_defecto(), ['http://127.0.0.1:8000/*'])

    @override_settings(APP_PUBLIC_URL=PUBLICA)
    def test_con_url_publica_se_suma_la_direccion_del_despliegue(self):
        self.assertIn(f'{PUBLICA}/*', configure_keycloak_realm.redirect_uris())
        self.assertIn(f'{PUBLICA}/*', configure_keycloak_logout.uris_por_defecto())

    @override_settings(APP_PUBLIC_URL=PUBLICA)
    def test_las_urls_por_defecto_no_se_contaminan_entre_llamadas(self):
        configure_keycloak_realm.redirect_uris()
        with override_settings(APP_PUBLIC_URL=''):
            self.assertNotIn(f'{PUBLICA}/*', configure_keycloak_realm.redirect_uris())
            self.assertNotIn(f'{PUBLICA}/*', configure_keycloak_logout.uris_por_defecto())


class RealmEnUnDespliegueTests(SimpleTestCase):
    @override_settings(APP_PUBLIC_URL=PUBLICA, OIDC_RP_CLIENT_SECRET='secreto-de-prueba')
    def test_un_cliente_nuevo_se_crea_con_la_direccion_publica(self):
        admin = _keycloak_falso(clientes=[])
        _correr('configure_keycloak_realm', admin)
        carga = admin.create_client.call_args.args[0]
        self.assertIn(f'{PUBLICA}/*', carga['redirectUris'])
        self.assertIn(f'{PUBLICA}/*', carga['attributes']['post.logout.redirect.uris'])
        self.assertEqual(carga['secret'], 'secreto-de-prueba')

    @override_settings(APP_PUBLIC_URL=PUBLICA)
    def test_un_cliente_existente_recibe_la_direccion_sin_perder_las_anteriores(self):
        existente = {
            'id': 'uuid-1', 'clientId': 'django-backend',
            'redirectUris': ['http://localhost:8000/*', 'http://127.0.0.1:8000/*'],
        }
        admin = _keycloak_falso(clientes=[existente])
        _correr('configure_keycloak_realm', admin)
        _, carga = admin.update_client.call_args.args
        self.assertEqual(
            carga['redirectUris'],
            ['http://localhost:8000/*', 'http://127.0.0.1:8000/*', f'{PUBLICA}/*'],
        )
        admin.create_client.assert_not_called()

    @override_settings(APP_PUBLIC_URL=PUBLICA)
    def test_si_la_direccion_ya_estaba_registrada_no_se_toca_nada(self):
        existente = {
            'id': 'uuid-1', 'clientId': 'django-backend',
            'redirectUris': ['http://localhost:8000/*', 'http://127.0.0.1:8000/*', f'{PUBLICA}/*'],
        }
        admin = _keycloak_falso(clientes=[existente])
        _correr('configure_keycloak_realm', admin)
        admin.update_client.assert_not_called()
        admin.create_client.assert_not_called()

    @override_settings(APP_PUBLIC_URL='')
    def test_en_desarrollo_un_cliente_existente_no_se_modifica(self):
        existente = {
            'id': 'uuid-1', 'clientId': 'django-backend',
            'redirectUris': ['http://localhost:8000/*', 'http://127.0.0.1:8000/*'],
        }
        admin = _keycloak_falso(clientes=[existente])
        _correr('configure_keycloak_realm', admin)
        admin.update_client.assert_not_called()


class LogoutEnUnDespliegueTests(SimpleTestCase):
    @override_settings(APP_PUBLIC_URL=PUBLICA)
    def test_suma_la_direccion_publica_a_los_post_logout_ya_registrados(self):
        existente = {
            'id': 'uuid-1', 'clientId': 'django-backend',
            'attributes': {'post.logout.redirect.uris': 'http://127.0.0.1:8000/*'},
        }
        admin = _keycloak_falso(clientes=[existente])
        admin.get_client.return_value = {'attributes': {'post.logout.redirect.uris': 'x'}}
        _correr('configure_keycloak_logout', admin)
        _, carga = admin.update_client.call_args.args
        self.assertEqual(
            carga['attributes']['post.logout.redirect.uris'],
            f'http://127.0.0.1:8000/*##{PUBLICA}/*',
        )
