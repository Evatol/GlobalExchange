#!/usr/bin/env bash
# Despliegue AUTOMÁTICO del entorno de PRODUCCIÓN de Global Exchange (Hito 8).
#
# En una máquina Ubuntu/Debian/Arch limpia, con el proyecto clonado y nada más,
# un solo comando deja funcionando: Nginx + gunicorn + PostgreSQL + Keycloak
# (modo producción, con su propia base) + el proceso que emite las facturas.
# Se puede repetir cuantas veces haga falta: no pierde datos ni cambia los
# secretos ya generados.
#
# Uso:
#
#   ./scripts/desplegar.sh                  # despliega (o actualiza) producción
#   ./scripts/desplegar.sh --ip 192.168.1.50      # dirección con la que se abrirá (alias: --host)
#   ./scripts/desplegar.sh --puerto 8088 --puerto-keycloak 8180   # si 80/8080 están ocupados
#   ./scripts/desplegar.sh --sin-demo       # sin usuarios ni datos de demostración
#   ./scripts/desplegar.sh --limpio         # BORRA los datos de producción y empieza de cero
#   ./scripts/desplegar.sh --sin-instalar   # no instalar Docker si falta (solo avisar)
#
# Otras acciones:
#
#   ./scripts/desplegar.sh verificar        # solo corre las comprobaciones
#   ./scripts/desplegar.sh estado           # contenedores y su salud
#   ./scripts/desplegar.sh logs [servicio]  # sigue los logs
#   ./scripts/desplegar.sh backup           # copia de las bases en backups/
#   ./scripts/desplegar.sh parar            # apaga todo (los datos se conservan)
#
# Los secretos se generan una sola vez en .env.deploy (permisos 600, fuera de
# git). Qué hace cada paso y qué hacer si algo falla: docs/produccion.md.
set -euo pipefail
cd "$(dirname "$0")/.."

COMPOSE_FILE="docker-compose.deploy.yml"
ENV_FILE=".env.deploy"
PROYECTO="globalexchange_prod"

ACCION="desplegar"
HOST_ARG=""
PUERTO_ARG=""
PUERTO_KC_ARG=""
SIN_DEMO="no"
LIMPIO="no"
INSTALAR_DOCKER="si"
EXTRA_LOGS=""

while [ $# -gt 0 ]; do
    case "$1" in
        desplegar|verificar|estado|logs|backup|parar) ACCION="$1" ;;
        --host|--ip)        HOST_ARG="${2:?--ip necesita un valor}"; shift ;;
        --puerto)           PUERTO_ARG="${2:?--puerto necesita un valor}"; shift ;;
        --puerto-keycloak)  PUERTO_KC_ARG="${2:?--puerto-keycloak necesita un valor}"; shift ;;
        --sin-demo)         SIN_DEMO="si" ;;
        --limpio)           LIMPIO="si" ;;
        --sin-instalar)     INSTALAR_DOCKER="no" ;;
        -h|--help)          sed -n '2,31p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *)
            if [ "$ACCION" = "logs" ] && [ -z "$EXTRA_LOGS" ]; then EXTRA_LOGS="$1"
            else echo "Opción desconocida: $1 (usa --help)" >&2; exit 1; fi ;;
    esac
    shift
done

titulo() { printf '\n== %s ==\n' "$1"; }
fallar() { printf 'ERROR: %s\n' "$1" >&2; exit 1; }

# ---------------------------------------------------------------- Docker ----
DOCKER=(docker)

instalar_docker() {
    local distro=""
    [ -r /etc/os-release ] && distro="$(. /etc/os-release; echo "${ID:-} ${ID_LIKE:-}")"
    case " $distro " in
        *" arch "*|*" cachyos "*)
            sudo pacman -S --needed --noconfirm docker docker-compose ;;
        *" ubuntu "*|*" debian "*)
            command -v curl >/dev/null 2>&1 || { sudo apt-get update && sudo apt-get install -y curl; }
            curl -fsSL https://get.docker.com | sudo sh ;;
        *)
            fallar "no sé instalar Docker en esta distribución ($distro). Instalalo a mano y volvé a correr el script." ;;
    esac
}

preparar_docker() {
    titulo "Docker"
    if ! command -v docker >/dev/null 2>&1; then
        [ "$INSTALAR_DOCKER" = "si" ] || fallar "Docker no está instalado (quitá --sin-instalar para que lo instale)."
        echo "   Docker no está instalado: se instala (pide sudo)."
        instalar_docker
    fi
    if ! docker info >/dev/null 2>&1; then
        # Servicio apagado o usuario fuera del grupo docker.
        if command -v systemctl >/dev/null 2>&1; then
            sudo systemctl enable --now docker >/dev/null 2>&1 || true
        fi
        if docker info >/dev/null 2>&1; then
            :
        elif sudo docker info >/dev/null 2>&1; then
            echo "   Tu usuario no está en el grupo docker: se usa sudo."
            DOCKER=(sudo docker)
        else
            fallar "el demonio de Docker no responde (probá: sudo systemctl start docker)."
        fi
    fi
    "${DOCKER[@]}" compose version >/dev/null 2>&1 \
        || fallar "falta el plugin 'docker compose' (paquete docker-compose-plugin o docker-compose)."
    echo "   $("${DOCKER[@]}" --version) · $("${DOCKER[@]}" compose version | head -1)"
}

compose() { "${DOCKER[@]}" compose -p "$PROYECTO" --env-file "$ENV_FILE" -f "$COMPOSE_FILE" "$@"; }

# ------------------------------------------------------------ Configuración --
aleatorio() {
    # Alfanumérico a propósito: sin caracteres que rompan un .env o una URL.
    { LC_ALL=C tr -dc 'A-Za-z0-9' </dev/urandom | head -c "$1"; } || true
}

valor() { grep -E "^$1=" "$ENV_FILE" 2>/dev/null | head -1 | cut -d= -f2- || true; }

fijar() {
    # fijar CLAVE VALOR: reemplaza la línea o la agrega.
    if grep -qE "^$1=" "$ENV_FILE"; then
        sed -i "s|^$1=.*|$1=$2|" "$ENV_FILE"
    else
        printf '%s=%s\n' "$1" "$2" >> "$ENV_FILE"
    fi
}

detectar_ip() {
    local ip=""
    if command -v ip >/dev/null 2>&1; then
        ip="$(ip route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="src") {print $(i+1); exit}}')"
    fi
    [ -n "$ip" ] || ip="$(hostname -I 2>/dev/null | awk '{print $1}')"
    echo "${ip:-127.0.0.1}"
}

preparar_config() {
    titulo "Configuración"
    if [ ! -f "$ENV_FILE" ]; then
        echo "   Primera vez: se generan los secretos en $ENV_FILE (fuera de git)."
        ( umask 077; : > "$ENV_FILE" )
        fijar DB_PASSWORD "$(aleatorio 32)"
        fijar KC_DB_PASSWORD "$(aleatorio 32)"
        fijar SECRET_KEY "$(aleatorio 64)"
        fijar KEYCLOAK_ADMIN_USER "admin"
        fijar KEYCLOAK_ADMIN_PASSWORD "$(aleatorio 24)"
        fijar OIDC_RP_CLIENT_SECRET "$(aleatorio 48)"
        fijar WEBHOOK_PAGO_SECRET "$(aleatorio 48)"
        fijar SEED_DEMO_USERS "true"
        fijar HTTP_PORT "80"
        fijar KC_PORT "8080"
        # Claves de Stripe (de prueba), correo y facturación que ya tengas en tu .env de
        # desarrollo: se copian una sola vez para poder mostrar esas funciones. Nunca van a git.
        if [ -f .env ]; then
            copiadas=""
            for clave in STRIPE_SECRET_KEY STRIPE_PUBLISHABLE_KEY EMAIL_BACKEND EMAIL_HOST_USER \
                         EMAIL_HOST_PASSWORD FACTURA_SEGURA_TOKEN FACTURACION_PROVEEDOR; do
                v="$(grep -E "^${clave}=" .env | head -1 | cut -d= -f2- | tr -d "\"'" || true)"
                if [ -n "$v" ]; then fijar "$clave" "$v"; copiadas="$copiadas $clave"; fi
            done
            [ -z "$copiadas" ] || echo "   Copiadas de tu .env:$copiadas"
        fi
    else
        echo "   Se reutilizan los secretos de $ENV_FILE."
    fi
    chmod 600 "$ENV_FILE"

    [ -z "$PUERTO_ARG" ]    || fijar HTTP_PORT "$PUERTO_ARG"
    [ -z "$PUERTO_KC_ARG" ] || fijar KC_PORT "$PUERTO_KC_ARG"
    if [ "$SIN_DEMO" = "si" ]; then fijar SEED_DEMO_USERS "false"; fi

    if [ -n "$HOST_ARG" ]; then
        fijar APP_HOST "$HOST_ARG"
    elif [ -z "$(valor APP_HOST)" ]; then
        fijar APP_HOST "$(detectar_ip)"
        echo "   Dirección detectada: $(valor APP_HOST) (para otra, usá --ip)."
        if [ "$(valor APP_HOST)" = "10.0.2.15" ]; then
            echo "   ⚠️  10.0.2.15 es la IP interna de una VM en modo NAT: desde afuera no se alcanza." >&2
            echo "      Pasá la IP con la que vas a abrir el sistema:  ./scripts/desplegar.sh --ip <IP>" >&2
        fi
    fi

    HTTP_PORT="$(valor HTTP_PORT)"; KC_PORT="$(valor KC_PORT)"; APP_HOST="$(valor APP_HOST)"
    if [ "$HTTP_PORT" = "80" ]; then URL_APP="http://${APP_HOST}"; else URL_APP="http://${APP_HOST}:${HTTP_PORT}"; fi
    URL_KC="http://${APP_HOST}:${KC_PORT}"
    # Las comprobaciones piden por la dirección local: no dependen de que la dirección
    # pública sea alcanzable desde esta misma máquina (no lo es con una VM en NAT, donde
    # solo existe gracias al reenvío de puertos del anfitrión).
    LOCAL_APP="http://127.0.0.1:${HTTP_PORT}"
    LOCAL_KC="http://127.0.0.1:${KC_PORT}"
    fijar APP_PUBLIC_URL "$URL_APP"
    DEMO="$(valor SEED_DEMO_USERS)"
    echo "   Aplicación: $URL_APP   ·   Keycloak: $URL_KC"
}

# ----------------------------------------------------------------- Red -------
puerto_ocupado() { ss -tln 2>/dev/null | awk '{print $4}' | grep -qE "[:.]$1\$"; }

revisar_puertos() {
    titulo "Puertos"
    # Si el stack propio ya está levantado, es normal que los tenga ocupados.
    if [ -n "$(compose ps -q 2>/dev/null || true)" ]; then
        echo "   El stack ya está levantado: se reutilizan los puertos."
    else
        local en_uso=""
        for p in "$HTTP_PORT" "$KC_PORT"; do
            if puerto_ocupado "$p"; then en_uso="$en_uso $p"; fi
        done
        if [ -n "$en_uso" ]; then
            echo "   Puertos ocupados por otro programa:$en_uso" >&2
            echo "   Usá otros:  ./scripts/desplegar.sh --puerto 8088 --puerto-keycloak 8180" >&2
            exit 1
        fi
        echo "   Libres: $HTTP_PORT (aplicación) y $KC_PORT (Keycloak)."
    fi
    # Firewall: solo si hay uno activo y conocido (ufw).
    if command -v ufw >/dev/null 2>&1 && sudo ufw status 2>/dev/null | grep -q "Status: active"; then
        echo "   ufw activo: se abren $HTTP_PORT y $KC_PORT."
        sudo ufw allow "${HTTP_PORT}/tcp" >/dev/null
        sudo ufw allow "${KC_PORT}/tcp" >/dev/null
    fi
}

# ------------------------------------------------------------- Despliegue ----
levantar() {
    if [ "$LIMPIO" = "si" ]; then
        titulo "Borrando los datos de producción (--limpio)"
        compose down -v --remove-orphans
        # Con datos nuevos, el secreto de la base y de Keycloak pueden seguir: no hay nada que heredar.
    fi

    titulo "Construyendo y levantando (la primera vez tarda unos minutos)"
    # --wait: vuelve cuando todos los servicios están sanos (o falla si alguno no lo logra).
    if ! compose up --build -d --wait --wait-timeout 900; then
        echo >&2
        echo "ERROR: algún servicio no llegó a estar sano. Estado y últimos logs:" >&2
        compose ps >&2 || true
        compose logs --tail 40 >&2 || true
        echo "Cómo resolverlo: docs/produccion.md, sección 'Si el despliegue falla'." >&2
        exit 1
    fi
}

cargar_demo() {
    titulo "Datos de demostración"
    if [ "$DEMO" = "true" ]; then
        # Idempotente: terminales con su caja y stock, clientes, cotizaciones y facturas de ejemplo.
        compose exec -T web python manage.py seed_datos_demo
        compose exec -T web python manage.py seed_reportes_demo
    else
        echo "   Omitidos (--sin-demo): el sistema queda sin usuarios ni datos."
    fi
}

# ----------------------------------------------------------- Verificación ----
PASARON=0; FALLARON=0
ok()    { printf '   ✅ %s\n' "$1"; PASARON=$((PASARON + 1)); }
no()    { printf '   ❌ %s\n' "$1"; FALLARON=$((FALLARON + 1)); }

http() {
    # http URL [curl-opts]: devuelve el cuerpo; falla si el código no es 2xx/3xx.
    curl -sS --max-time 15 "$@"
}
codigo() { curl -sS -o /dev/null --max-time 15 -w '%{http_code}' "$@" 2>/dev/null || echo 000; }

verificar() {
    titulo "Verificación"
    PASARON=0; FALLARON=0
    local c cuerpo

    c="$(codigo "$LOCAL_APP/api/divisas/")"
    [ "$c" = "200" ] && ok "La aplicación responde (HTTP $c)" || no "La aplicación no responde en el puerto $HTTP_PORT (HTTP $c)"

    c="$(http -D - -o /dev/null "$LOCAL_APP/api/divisas/" 2>/dev/null | tr -d '\r' | grep -i '^server:' || true)"
    case "$c" in *nginx*) ok "Atiende Nginx ($c)" ;; *) no "No se ve a Nginx delante de la app ($c)" ;; esac

    cuerpo="$(http "$LOCAL_APP/no-existe-esta-pagina/" 2>/dev/null || true)"
    if echo "$cuerpo" | grep -qiE 'DEBUG = True|Traceback|URLconf defined'; then
        no "DEBUG está encendido: una URL inexistente muestra detalles internos"
    else
        ok "DEBUG apagado (una URL inexistente no muestra detalles internos)"
    fi

    c="$(codigo "$LOCAL_APP/static/admin/css/base.css")"
    [ "$c" = "200" ] && ok "Nginx sirve los estáticos (HTTP $c)" || no "Los estáticos no se sirven (HTTP $c)"

    c="$(http -D - -o /dev/null "$LOCAL_APP/oidc/authenticate/" 2>/dev/null | tr -d '\r' | grep -i '^location:' || true)"
    case "$c" in
        *"$URL_KC"*) ok "El login redirige a Keycloak por la dirección pública ($URL_KC)" ;;
        *) no "El login no redirige a Keycloak: '$c'" ;;
    esac

    c="$(codigo "$LOCAL_KC/realms/GlobalExchange/.well-known/openid-configuration")"
    [ "$c" = "200" ] && ok "Keycloak en modo producción responde y el realm GlobalExchange existe" \
                     || no "Keycloak no responde o falta el realm (HTTP $c)"

    cmd="$("${DOCKER[@]}" inspect -f '{{join .Config.Cmd " "}}' "$(compose ps -q keycloak)" 2>/dev/null || true)"
    case "$cmd" in
        *start-dev*) no "Keycloak corre en start-dev" ;;
        *start*)     ok "Keycloak corre en modo producción (start), con su propia base PostgreSQL" ;;
        *)           no "No pude confirmar el modo de Keycloak ($cmd)" ;;
    esac

    if [ -z "$(compose ps -q --status running postgres)" ]; then no "Postgres no está corriendo"
    elif "${DOCKER[@]}" ps --filter "id=$(compose ps -q postgres)" --format '{{.Ports}}' | grep -q -- '->'; then no "Postgres está publicado hacia afuera"
    else ok "Postgres solo es accesible desde la red interna de Docker"; fi

    if [ -z "$(compose ps -q --status running facturas)" ]; then no "El proceso de facturas no está corriendo"
    else ok "El proceso que emite las facturas está corriendo"; fi

    if compose exec -T web python manage.py check --deploy 2>&1 | grep -qE 'ERRORS|CRITICAL'; then
        no "manage.py check --deploy reporta errores"
    else
        ok "manage.py check --deploy sin errores (solo avisos de HTTPS, documentados)"
    fi

    local args=""
    [ "$DEMO" = "true" ] || args="--sin-datos"
    if salida="$(compose exec -T web python manage.py verificar_despliegue $args 2>&1)"; then
        ok "Verificación funcional (base, facturación, PDF, cajas y terminales)"
    else
        no "Verificación funcional:"; echo "$salida" | sed 's/^/        /'
    fi

    # Informativo (no cuenta como falla): ¿se alcanza la dirección pública desde esta misma máquina?
    if [ "$(codigo "$URL_APP/api/divisas/")" = "200" ]; then
        printf '   ✅ %s\n' "La dirección pública $URL_APP también responde desde acá"
    else
        printf '   ℹ️  %s\n' "$URL_APP no responde desde esta máquina. Es normal con una VM en NAT: lo que importa es que el reenvío de puertos del anfitrión apunte al $HTTP_PORT y al $KC_PORT."
    fi

    echo
    if [ "$FALLARON" -gt 0 ]; then
        echo "   Resultado: $PASARON correctas, $FALLARON con falla."
        echo "   Cómo resolverlo: docs/produccion.md, sección 'Si el despliegue falla'."
        return 1
    fi
    echo "   Resultado: $PASARON comprobaciones correctas, ninguna con falla."
}

resumen() {
    cat <<FIN

========================================================================
 PRODUCCIÓN LISTA
========================================================================

  Aplicación ..... $URL_APP/
  Keycloak ....... $URL_KC/   ($(valor KEYCLOAK_ADMIN_USER) / $(valor KEYCLOAK_ADMIN_PASSWORD))
  Desde otro equipo de la red abrí esas mismas direcciones.

FIN
    if [ "$DEMO" = "true" ]; then
        cat <<'FIN'
  Usuarios de demostración (contraseña de todos: Demo1234!)
    admin_demo      administrador
    analista_demo   analista
    cliente_demo    usuario final
    cajero_demo     cajero

  Son públicos (están en el repositorio): para un uso real, volvé a desplegar
  con --sin-demo y creá tus usuarios desde Keycloak.

FIN
    fi
    cat <<FIN
  Secretos generados: $ENV_FILE (no se sube a git; guardalo, sin él no se
  puede volver a entrar a la base ni a Keycloak).

  Estado:    ./scripts/desplegar.sh estado
  Logs:      ./scripts/desplegar.sh logs web
  Respaldo:  ./scripts/desplegar.sh backup
  Apagar:    ./scripts/desplegar.sh parar
========================================================================
FIN
}

# ---------------------------------------------------------------- Acciones ---
case "$ACCION" in
    desplegar)
        preparar_docker
        preparar_config
        revisar_puertos
        levantar
        cargar_demo
        if verificar; then resumen; else exit 1; fi
        ;;
    verificar)
        preparar_docker; [ -f "$ENV_FILE" ] || fallar "no hay despliegue: corré ./scripts/desplegar.sh"
        preparar_config; verificar
        ;;
    estado)
        preparar_docker; [ -f "$ENV_FILE" ] || fallar "no hay despliegue: corré ./scripts/desplegar.sh"
        compose ps
        ;;
    logs)
        preparar_docker; [ -f "$ENV_FILE" ] || fallar "no hay despliegue: corré ./scripts/desplegar.sh"
        compose logs -f --tail 100 $EXTRA_LOGS
        ;;
    backup)
        preparar_docker; [ -f "$ENV_FILE" ] || fallar "no hay despliegue: corré ./scripts/desplegar.sh"
        mkdir -p backups
        sello="$(date +%Y%m%d-%H%M%S)"
        compose exec -T postgres pg_dump -U postgres Global_Exchange \
            | gzip > "backups/app-$sello.sql.gz" || fallar "falló el respaldo de la aplicación"
        compose exec -T keycloak_db pg_dump -U keycloak keycloak | gzip > "backups/keycloak-$sello.sql.gz" \
            || fallar "falló el respaldo de Keycloak"
        echo "Respaldos en backups/: app-$sello.sql.gz y keycloak-$sello.sql.gz"
        ;;
    parar)
        preparar_docker; [ -f "$ENV_FILE" ] || fallar "no hay despliegue: corré ./scripts/desplegar.sh"
        compose down
        echo "Apagado. Los datos se conservan; ./scripts/desplegar.sh lo vuelve a levantar."
        ;;
esac
