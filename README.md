# StoryBot: Robot Cuentacuentos

**StoryBot** es un robot narrador de cuentos para niños de 3 a 6 años que funciona 100% sin conexión a internet. Ejecuta modelos de IA localmente en una placa NVIDIA Jetson Orin Nano Super 8GB.

## Características

- **Cuentos narrados**: Toca una tarjeta NFC y el robot reproduce el cuento en audio
- **Cuentos interactivos**: Los niños eligen el camino de la historia
- **Cuentos inventados por IA**: Generación automática de cuentos con modelos locales
- **Impresión de pegatinas**: Imprime dibujos para colorear en Brother QL-820NWB (Bluetooth)
- **Panel de administración**: Gestión de contenidos desde móvil (WiFi local)

## Hardware Requerido

| Componente | Descripción |
|------------|-------------|
| NVIDIA Jetson Orin Nano Super 8GB | Unidad de procesamiento principal |
| SSD NVMe M.2 (recomendado) | Almacenamiento rápido para modelos de IA |
| Lector NFC USB ACR122U | Lectura de tarjetas NFC |
| Tarjetas NFC NTAG213 | Identificación de cuentos |
| Pantalla táctil 7" HDMI | Interfaz para niños |
| Impresora Brother QL-820NWB (Bluetooth) | Impresión de pegatinas |
| Router TP-Link TL-WR802N | Red WiFi local para docentes |
| Tira LED RGB | Iluminación ambiental |

## Configuración del Jetson Orin Nano

### Requisitos previos

- SSD NVMe M.2 500GB instalado en la Jetson
- PC host con Linux (Ubuntu recomendado) y conexión USB
- Cable USB-C (Jetson) a USB-A (PC host)
- Jumper o cable para cortocircuitar pines FC REC y GND (header de 14 pines)
- Cuenta gratuita de [NVIDIA Developer](https://developer.nvidia.com/)
- Acceso a internet para descargar JetPack

### Flasheo inicial vía USB al SSD NVMe (JetPack 7.2.1 / L4T R39.2.1)

Este método flashea el firmware y el sistema operativo directamente al SSD NVMe sin necesidad de tarjeta microSD.

#### 1. Poner la Jetson en modo Force Recovery

1. Apaga la Jetson y desconéctala de la corriente.
2. Asegúrate de que el SSD NVMe de 500 GB está instalado en la ranura M.2.
3. Localiza el header de J14 (12 pines) en la carrier board.
4. Cortocircuita los pines **FC REC** y **GND** (pines 9 y 10) con un jumper o cable.
5. Conecta el cable USB-C de la Jetson al puerto USB-A del PC host.
6. Conecta la fuente de alimentación a la Jetson para encenderla.
7. Deja el jumper conectado hasta que el flasheo comience.

#### 2. Verificar que el host detecta la Jetson

En tu PC host, ejecuta:

```bash
lsusb
```

Deberías ver un dispositivo de NVIDIA (algo como `NVIDIA Corp. APX`). Si no aparece, revisa el cable USB-C y que el jumper esté bien colocado.

#### 3. Descargar JetPack 7.2.1 (L4T R39.2.1)

Descarga estos dos ficheros desde la [página de Jetson Linux R39.2.1](https://developer.nvidia.com/embedded/jetpack/downloads) (necesitas iniciar sesión con tu cuenta NVIDIA Developer):

1. **L4T Driver Package (BSP)** — [Jetson_Linux_R39.2.1_aarch64.tbz2] (https://developer.download.nvidia.com/embedded/L4T/r39_Release_v2.1/release/Jetson_Linux_R39.2.1_aarch64.tbz2)
2. **Sample Root Filesystem** — [Tegra_Linux_Sample-Root-Filesystem_R39.2.1_aarch64.tbz2](https://developer.download.nvidia.com/embedded/L4T/r39_Release_v2.1/release/Tegra_Linux_Sample-Root-Filesystem_R39.2.1_aarch64.tbz2)

#### 4. Preparar y flashear

En el PC host, ejecuta los siguientes comandos:

```bash
# instala  los paquetes necesarios
sudo apt install  qemu-user-static binfmt-support
sudo dpkg-reconfigure qemu-user-static
# Extraer el BSP
tar xf Jetson_Linux_R39.2.1_aarch64.tbz2

# Extraer el sistema de ficheros raíz dentro del directorio rootfs del BSP
cd Linux_for_Tegra/rootfs/
sudo tar xpf ../../Tegra_Linux_Sample-Root-Filesystem_R39.2.1_aarch64.tbz2
cd ..

# Instalar prerequisitos del flasheo
sudo tools/l4t_flash_prerequisites.sh

# Aplicar los binarios de NVIDIA al rootfs
sudo ./apply_binaries.sh

# Flashear al SSD NVMe (la Jetson debe estar en modo recovery)
sudo ./tools/kernel_flash/l4t_initrd_flash.sh \
  --external-device nvme0n1p1 \
  -p "-c ./bootloader/generic/cfg/flash_t234_qspi.xml" \
  -c ./tools/kernel_flash/flash_l4t_t234_nvme.xml \
  --showlogs --network usb0 \
  jetson-orin-nano-devkit external
```

El proceso tarda unos minutos. Al finalizar verás el mensaje:

```
Flash is successful
Reboot device
```

#### 5. Primer arranque

1. **Retira el jumper** entre los pines FC REC y GND.
2. **Desconecta el cable USB-C** del PC host.
3. **Conecta** un monitor (HDMI/DisplayPort), teclado y ratón USB.
4. **Reinicia la Jetson** — desconecta la alimentación, espera unos segundos y vuelve a conectarla.

La Jetson arrancará desde el SSD NVMe y mostrará el asistente de configuración inicial de Ubuntu (**oem-config**), donde configurarás idioma, usuario, contraseña, zona horaria, etc.

> **Si la pantalla permanece en negro** más de un par de minutos, presiona **Escape** durante el arranque para acceder al menú UEFI y verifica que el NVMe está primero en el orden de arranque.

#### 6. Verificar la instalación

Una vez dentro del escritorio, verifica que JetPack está instalado:

```bash
cat /etc/nv_tegra_release
```

E instala los componentes completos de JetPack (CUDA, cuDNN, TensorRT, etc.):

```bash
sudo apt update
sudo dpkg-reconfigure locales
sudo dpkg-reconfigure keyboard-configuration
sudo apt install nvidia-jetpack
```

### Activar modo MAXN SUPER

Para obtener el máximo rendimiento:

1. Haz clic en el icono de NVIDIA en la barra superior de Ubuntu
2. Selecciona **Power Mode**
3. Elige **MAXN SUPER** para habilitar el rendimiento máximo

## Modelo de IA

- **LLM**: Qwen3.5 4B Instruct (Q4_K_M) via llama.cpp / `llama-server` (~3.4GB RAM)
- **TTS**: Piper TTS con voces en español (~400MB RAM)
- **Imágenes**: Stable Diffusion 1.5 + LCM LoRA (~2.8GB RAM) — *planificado*

## Arquitectura de Software

```
┌─────────────────────────────────────────┐
│  Dispositivos externos (WiFi local)    │
│  Móvil/portátil docente → /admin        │
└────────────────┬────────────────────────┘
                 │ HTTP/SSE
┌────────────────▼────────────────────────┐
│         FASTAPI (puerto 8000)           │
│  /        → Interfaz niños (kiosk)     │
│  /admin   → Panel docentes             │
│  /api/*   → Endpoints REST + SSE       │
└────────────────┬────────────────────────┘
                 │
┌────────────────▼────────────────────────┐
│         HardwareManager                │
│  NFC │ LEDs │ TTS (Piper) │ Audio      │
└────────────────┬────────────────────────┘
                 │
┌────────────────▼────────────────────────┐
│         StoryManager                   │
│  CRUD cuentos │ Mapeo NFC │ Storage    │
└────────────────────────────────────────┘
```

## Installation

### Requisitos previos

- Python 3.10+
- uv (gestor de paquetes)
- JetPack 7.2.1 instalado (L4T R39.2.1, Ubuntu 24.04)

### Dependencias del sistema (JetPack 7.2.1)

JetPack 7.2.1 incluye las siguientes librerías CUDA 13.2 que se instalan vía apt:

```bash
# Instalar JetPack completo (incluye todas las librerías CUDA)
sudo apt update
sudo apt install nvidia-jetpack

# O instalar librerías específicas manualmente:
sudo apt install \
    libcudnn9-cuda-13 \
    libcudnn9-dev-cuda-13 \
    libcusolver-13-2 \
    libcusparse-13-2 \
    libcurand-13-2 \
    libcufft-13-2 \
    libcublas-13-2 \
    libnvjpeg-13-2 \
    libnvjitlink-13-2
```

**Componentes incluidos en JetPack 7.2.1** (versiones instaladas en el dispositivo):

| Componente | Versión |
|------------|---------|
| Jetson Linux (L4T) | R39.2.1 |
| Ubuntu | 24.04 LTS |
| CUDA | 13.2 |
| TensorRT | 10.16.2 |
| cuDNN | 9.20.0 |
| VPI | 4.1.4 |
| OpenCV | 4.8.0 |
| Vulkan | 1.4 |

#### Compilar llama.cpp

Para ejecutar [llama-server](https://github.com/ggml-org/llama.cpp) con aceleración CUDA en la Jetson (arch 87):

```bash
sudo apt install ccache
```

```bash
cmake -B build \
    -DGGML_CUDA=ON \
    -DCMAKE_CUDA_COMPILER=/usr/local/cuda-13.2/bin/nvcc \
    -DCMAKE_CUDA_ARCHITECTURES="87" \
    -DCMAKE_BUILD_TYPE=Release \
    -DLLAMA_BUILD_TESTS=OFF \
    -DLLAMA_BUILD_EXAMPLES=OFF \
    -DGGML_CUDA_FA_ALL_QUANTS=ON \
    -DGGML_NATIVE=ON

cmake --build build --config Release -j$(nproc)
```

#### Compilar whisper.cpp (transcripción de audio)

Las historias subidas en audio desde `/admin` se transcriben a texto con
[whisper.cpp](https://github.com/ggml-org/whisper.cpp). Se necesita `ffmpeg`
(conversión a WAV 16 kHz mono) y el binario `whisper-cli`:

```bash
sudo apt install ccache ffmpeg cmake

git clone https://github.com/ggml-org/whisper.cpp
cd whisper.cpp

# Compilación solo CPU: el código invoca whisper-cli con --no-gpu, así que
# las flags CUDA no tendrían ningún efecto en ejecución.
cmake -B build -DCMAKE_BUILD_TYPE=Release

cmake --build build --config Release -j$(nproc)

# Descargar el modelo multilingüe small (~466 MB)
./models/download-ggml-model.sh small
```

Esto deja el binario en `build/bin/whisper-cli` y el modelo en
`models/ggml-small.bin`, ambos dentro del directorio `whisper.cpp`. Estos pasos
los automatiza `deploy/install_whisper.sh` (y `deploy/install.sh` lo ejecuta en
modo IA).

**No hace falta configurar rutas** si whisper.cpp está en `~/whisper.cpp` (el
home del usuario que ejecuta StoryBot): cuando el binario o el modelo
configurados no existen, la aplicación usa automáticamente
`~/whisper.cpp/build/bin/whisper-cli` y `~/whisper.cpp/models/ggml-small.bin`.
Por eso `content/config.json` no lleva rutas de ninguna máquina concreta, y una
actualización OTA (que restaura los ficheros del repositorio) no desactiva la
transcripción.

Solo si lo instalas en otra ubicación, apunta a ambos con rutas absolutas en
`content/config.json`:

```json
{
  "whisper_bin": "/opt/whisper.cpp/build/bin/whisper-cli",
  "whisper_model": "/opt/whisper.cpp/models/ggml-small.bin"
}
```

Valores por defecto si no se sobrescriben:

- `transcription_enabled`: `true`
- `whisper_bin`: `whisper-cli` (se resuelve vía PATH; si no, `~/whisper.cpp/build/bin/whisper-cli`)
- `whisper_model`: `models/whisper/ggml-small.bin` (relativa a la raíz del proyecto; si no existe, `~/whisper.cpp/models/ggml-small.bin`)

Tras editar `content/config.json` hay que reiniciar el servicio
(`sudo systemctl restart storybot`): `ConfigManager` cachea los ajustes al
arrancar.

La transcripción se ejecuta en segundo plano al subir/reemplazar el audio de
una historia, en CPU (`--no-gpu`) para no competir con llama-server/SD por la
memoria unificada de 8 GB. Si falta el binario, el modelo o ffmpeg, la subida
funciona igualmente y simplemente no se genera transcripción.



### Despliegue

El mismo script `deploy/install.sh` sirve para los dos tipos de despliegue.
**Auto-detecta** si hay una GPU NVIDIA y adapta la instalación, pero el modo
puede forzarse con `--ai` / `--no-ai`:

| Despliegue | Hardware | Modo IA | `.env` |
|------------|----------|---------|--------|
| **Jetson** (producción completa) | Jetson Orin Nano Super (o PC con GPU NVIDIA) | Sí — LLM + TTS + portadas SD, kiosk Firefox, autologin | `STORYBOT_AI=1` |
| **Sin Jetson** (solo cuentos) | Cualquier Linux sin GPU | No — solo cuentos narrados + panel admin | `STORYBOT_AI=0` |

#### Paso previo: crear `.env`

El instalador **no usa un usuario fijo**: lee `INSTALL_USER` desde `.env`. Antes
de instalar, copia la plantilla y ajusta el usuario del sistema que será el
propietario del despliegue:

```bash
# Clonar el repositorio (en el home del usuario de instalación)
git clone https://github.com/IES-Santiago-Apostol-ARI/storybot.git 
cd ~/storybot

# Crear .env a partir de la plantilla y definir INSTALL_USER
cp .env.example .env
# Edita .env y pon INSTALL_USER=<tu_usuario>
```

`install.sh` escribe automáticamente `STORYBOT_AI` en `.env` (1 o 0) según el
modo detectado o forzado, conservando la línea `INSTALL_USER`.

#### Instalación en Jetson (con IA, `STORYBOT_AI=1`)

```bash
# Auto-detección de GPU (recomendado en el Jetson)
sudo bash deploy/install.sh

# O forzar el modo IA explícitamente
sudo bash deploy/install.sh --ai
```

Además de lo común, en modo IA el script:
- Instala `nvidia-jetpack` (drivers GPU + CUDA + TensorRT + cuDNN)
- Descarga modelos Piper TTS (voz española)
- Configura autologin GDM3 para el usuario de `INSTALL_USER`
- Crea autostart GNOME para Firefox en modo kiosk (pantalla táctil)
- Desactiva el apagado de pantalla y oculta el cursor
- Configura `sudo` sin contraseña para controlar `llama-server`
- Compila `llama.cpp` con CUDA, descarga el modelo y habilita `llama-server.service` (`deploy/install_llama_server.sh`)
- Instala la pila de portadas Stable Diffusion en `~/sd-cover` (`deploy/install_sd_cover.sh`)
- Compila `whisper.cpp` en `~/whisper.cpp` y descarga el modelo `small` (`deploy/install_whisper.sh`)
- Asigna SPI1 al conector de 40 pines para la tira LED (requiere reiniciar)

Estos pasos son idempotentes (se pueden repetir) y, si alguno falla, el
instalador avisa y continúa. Con `--dev` se omiten las descargas y compilaciones.
Repetir el instalador es seguro: conserva el modo elegido (`--ai` / `--no-ai` /
`--dev` se recuerdan en `.env` y se cambian volviéndolos a pasar; `--no-dev`
vuelve a las descargas) y termina lo que quedó a medias (descargas cortadas,
compilaciones o instalaciones de paquetes interrumpidas).

#### Instalación sin Jetson (solo cuentos, `STORYBOT_AI=0`)

Para un equipo sin GPU, donde solo se reproducen cuentos narrados y se gestiona
el contenido desde el panel de administración:

```bash
sudo bash deploy/install.sh --no-ai
```

En este modo se **omiten** `nvidia-jetpack`, los modelos TTS, el autologin GDM3,
el kiosk de Firefox y los permisos de `llama-server`. El panel queda accesible
en `http://localhost/admin`.

#### Pasos comunes a ambos despliegues

En cualquiera de los dos modos, el script:
- Crea entorno virtual Python con uv e instala dependencias
- Instala y habilita `pcscd` (daemon PC/SC para lector NFC ACR122U)
- Desactiva módulos kernel conflictivos (`pn533_usb`, `pn533`, `nfc`) que impiden que pcscd acceda al ACR122U
- Configura servicio systemd para FastAPI (`storybot.service`, con dependencia en `pcscd`)
- Instala Nginx como proxy inverso (puerto 80 -> 8000)
- Despliega la regla polkit para gestión WiFi
- Imprime instrucciones para configurar el AP WiFi TP-Link

Los cambios en `deploy/` (nginx, systemd, ...) no se aplican al actualizar el
código: hay que volver a ejecutar `sudo bash deploy/install.sh`.

> **Nota NFC:** El lector ACR122U usa la pila PC/SC estándar vía `pyscard` + `pcscd`. No se usa `nfcpy` (la propia documentación de nfcpy desaconseja el ACR122U por sus limitaciones de acceso directo al PN532).

> **Nota permisos NFC (polkit):** En sistemas Ubuntu recientes, `pcscd` usa polkit para controlar el acceso. Si al ejecutar como usuario normal obtienes el error `EstablishContextException: Access denied (0x8010006A)`, necesitas crear una regla polkit:
>
> ```bash
> sudo tee /etc/polkit-1/rules.d/50-pcscd.rules <<'EOF'
> polkit.addRule(function(action, subject) {
>     if (action.id == "org.debian.pcsc-lite.access_pcsc" &&
>         subject.isInGroup("plugdev")) {
>         return polkit.Result.YES;
>     }
> });
> EOF
> sudo systemctl restart pcscd
> ```
>
> El archivo de la regla también está disponible en `deploy/50-pcscd.rules`. Asegúrate de que tu usuario pertenece al grupo `plugdev` (`sudo usermod -aG plugdev $USER`).

Para iniciar manualmente después de la instalación:

```bash
sudo systemctl start storybot
```

### Configuración

Crea un archivo `.env` en la raíz del proyecto (`cp .env.example .env`) con las variables de configuración necesarias. El servicio systemd lo carga automáticamente al arrancar.

Variables que deben escribirse en `.env`:

| Variable | ¿Obligatoria? | Quién la escribe | Para qué sirve |
|----------|---------------|------------------|----------------|
| `INSTALL_USER` | Sí, antes de ejecutar `deploy/install.sh` | Tú, a mano | Usuario del sistema propietario del despliegue |
| `STORYBOT_AI` | No | `deploy/install.sh` (puedes cambiarla a mano) | Activa (`1`) o desactiva (`0`) las funciones de IA |

No hay más variables: el resto de ajustes (LED, NFC, impresora, voz, rutas de
whisper…) se guardan en `content/config.json`, no en `.env`. Las variables
`TESTING`, `STORYBOT_SWEEP_TEST` y `STORYBOT_LIFESPAN_TEST` son solo para la
suite de pruebas y **no** deben ponerse en `.env`.

#### `INSTALL_USER`

Usuario del sistema propietario del despliegue. **Obligatorio** antes de ejecutar `deploy/install.sh`: el instalador lo lee de `.env` (no hay usuario fijo por defecto) y lo usa para el usuario del servicio systemd, la propiedad de ficheros, el autologin GDM3, el autostart del kiosk, `uv` y los modelos TTS.

```bash
# .env
INSTALL_USER=ari
```

#### `STORYBOT_AI`

Controla la detección de capacidades de IA y distingue entre el despliegue en **Jetson** (`STORYBOT_AI=1`) y el despliegue **sin Jetson / solo cuentos** (`STORYBOT_AI=0`). Si no se define, el sistema auto-detecta el hardware al arrancar (CUDA + RAM). `deploy/install.sh` escribe este valor automáticamente.

| Valor | Comportamiento |
|-------|---------------|
| *(no definida)* | Auto-detección: comprueba GPU CUDA y RAM disponible |
| `1` | Forzar IA activada (Jetson / GPU — ignora detección hardware) |
| `0` | Forzar IA desactivada (sin Jetson — omite todas las pruebas) |

Ejemplo:

```bash
# .env
INSTALL_USER=ari
STORYBOT_AI=1
```

Para desarrollo local, también se puede pasar como variable de entorno inline:

```bash
STORYBOT_AI=0 uv run uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
```

## Uso

### Ejecutar el servidor de desarrollo

```bash
uv run uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
```

### Interfaz de niños

Accede desde la pantalla táctil del robot: `http://localhost/`

### Panel de administración

Accede desde un dispositivo móvil conectado a la red WiFi "StoryBot": `http://storybot.local/admin` (o la IP que el TP-Link asignó al robot, visible en su lista de clientes DHCP)

## Pruebas

```bash
# Ejecutar todas las pruebas en serie
uv run pytest

# Ejecutar todas las pruebas en paralelo (más rápido; requiere el grupo
# `parallel` con pytest-xdist)
uv sync --group parallel
uv run --group parallel pytest -q -n auto --dist loadfile

# Ejecutar con cobertura
uv run pytest --cov=app --cov-report=html
```

Usa la ejecución en serie para depurar un test concreto (los fallos son más
fáciles de leer) y la en paralelo para pasar la suite completa rápido; `--dist
loadfile` es obligatorio porque hay tests que comparten un fichero auxiliar
dentro de su módulo.

### Prueba de la tira LED (`deploy/led_selftest.py`)

Script independiente para comprobar **solo** la tira WS2812B en el Jetson.
Escribe directamente por SPI (`/dev/spidev0.0`, pin 19 del conector de 40
pines) usando el codificador y la configuración del proyecto, sin pasar por la
aplicación FastAPI. Sirve para confirmar el cableado y localizar un LED muerto.

```bash
cd ~/storybot
.venv/bin/python deploy/led_selftest.py                 # todas las pruebas
.venv/bin/python deploy/led_selftest.py --test solids   # solo una prueba
.venv/bin/python deploy/led_selftest.py --bright        # brillo al 100 % (ignora el tope del 30 %)
```

| Prueba (`--test`) | Qué hace | Qué comprueba |
|-------------------|----------|---------------|
| `solids` | Rojo, verde, azul y blanco fijos | Canales y orden de color (GRB) |
| `walk` | Enciende un LED cada vez, del 0 al último | Dónde se corta o se corrompe la señal |
| `fill` | Relleno acumulativo 0..i | El paso en que deja de crecer = LED muerto |
| `ramp` | Blanco del 0 al 100 % | Fundido suave = señal y alimentación correctas |
| `prod` | Azul con el tope y la gamma configurados | Lo que muestra realmente la aplicación |

A tener en cuenta:

- Usa `led_count` de la configuración (23 por defecto). Con una tira más corta,
  `walk` y `fill` dedican sus últimos pasos a LEDs que no existen.
- Ejecútalo con el kiosk en reposo: la aplicación usa el mismo dispositivo SPI,
  pero solo reescribe la tira cuando cambia su fotograma. Durante una
  reproducción o una generación ambos se pisarían.
- En reposo la tira se ve **apagada**: el color de reposo (`led_idle_color`,
  `#1A0F00`) queda en negro tras aplicar el tope de brillo y la gamma. No es un
  fallo de la tira.
- Si no se enciende nada, ejecuta `scripts/verify_hardware.sh` (comprueba que el
  pin 19 está realmente asignado a SPI1) y revisa las notas de cableado de
  `deploy/led-uat-checklist.md` (con un TXS0108E, **OE debe ir a 3,3 V**).

## Estándares de Código

### Formateo

```bash
uv run black .
```

### Linting

```bash
uv run ruff check . --fix
```

### Tipos

```bash
uv run mypy
```

GitHub ejecuta los tests, ruff, black y mypy en cada subida
(`.github/workflows/ci.yml`).

## Endpoints API

| Endpoint | Método | Descripción |
|----------|--------|-------------|
| `/api/stories` | GET | Listar todos los cuentos |
| `/api/stories` | POST | Crear nuevo cuento (audio + metadatos) |
| `/api/stories/{id}` | GET | Obtener cuento por ID |
| `/api/stories/{id}` | PUT | Actualizar cuento (audio/cover/metadatos) |
| `/api/stories/{id}` | DELETE | Eliminar cuento |
| `/api/stories/{id}/nfc` | POST | Asignar tarjeta NFC a un cuento |
| `/api/stories/nfc/{uid}` | GET | Buscar cuento por UID de tarjeta NFC |
| `/api/nfc/read` | GET | Stream de eventos NFC (SSE) |
| `/api/nfc/status` | GET | Estado del servicio NFC |
| `/api/system/status` | GET | Estado del sistema y hardware |
| `/api/system/rescan` | POST | Re-escanear hardware |
| `/api/system/led` | POST | Controlar LEDs RGB (color + brillo) |
| `/api/system/led/off` | POST | Apagar LEDs |
| `/api/generate/story` | POST | Generar cuento con IA (SSE) — *planificado* |
| `/api/generate/status/{task_id}` | GET | Progreso de generación (SSE) — *planificado* |
| `/api/printer/print` | POST | Imprimir pegatina — *planificado* |

## Desarrollo

### Estructura del proyecto

```
storybot/
├── app/
│   ├── main.py              # Punto de entrada FastAPI
│   ├── config.py            # Configuración
│   ├── dependencies.py      # Inyección de dependencias FastAPI
│   ├── routers/             # Endpoints API
│   │   ├── stories.py       # CRUD de cuentos + asignación NFC
│   │   ├── nfc.py           # Lectura NFC (SSE) + estado
│   │   ├── system.py        # Estado hardware + LEDs
│   │   ├── generate.py      # Generación IA — *planificado*
│   │   └── printer.py       # Impresora — *planificado*
│   ├── services/            # Lógica de negocio
│   │   ├── base.py          # Clase base para servicios hardware
│   │   ├── hardware_manager.py  # Detección y gestión de hardware
│   │   ├── story_manager.py # CRUD cuentos + mapeo NFC
│   │   ├── tts_engine.py    # Piper TTS
│   │   ├── nfc_handler.py   # Lector NFC ACR122U
│   │   ├── led_controller.py # LEDs RGB
│   │   ├── audio_player.py  # Reproducción de audio
│   │   ├── model_manager.py # Carga de modelos — *planificado*
│   │   ├── story_generator.py # Generación IA — *planificado*
│   │   ├── image_generator.py # Stable Diffusion — *planificado*
│   │   ├── printer_handler.py # Brother QL-820NWB — *planificado*
│   │   └── content_manager.py  # Gestión multimedia — *planificado*
│   └── models/              # Esquemas Pydantic
│       ├── story.py         # Story, StoryCreate, StoryList, NFCAssignRequest
│       └── system.py        # SystemStatus, HardwareState
├── static/
│   ├── children/            # Interfaz niños (kiosk)
│   │   ├── index.html
│   │   ├── script.js
│   │   ├── styles.css
│   │   └── assets/          # Sonidos (chime.mp3, tap.mp3)
│   ├── admin/               # Panel docentes
│   │   ├── index.html
│   │   ├── script.js
│   │   └── styles.css
│   └── shared/              # Recursos compartidos
│       └── theme.css
├── content/                 # Contenido almacenado
│   ├── stories/             # Cuentos con audio y cover
│   ├── interactive/         # Cuentos interactivos — *planificado*
│   └── images/              # Imágenes generadas — *planificado*
├── deploy/                  # Scripts y configs de despliegue
│   ├── install.sh           # Instalación completa en Jetson
│   ├── download-models.sh   # Descarga modelos Piper TTS
│   ├── setup-wifi-ap.sh     # Configuración AP WiFi
│   ├── storybot.service     # Servicio systemd FastAPI
│   ├── storybot-kiosk.service # Servicio systemd kiosk
│   ├── storybot-nfc-reset.service # Reset NFC al arranque
│   ├── storybot-reset-nfc.sh # Script reset módulos NFC kernel
│   ├── bluetooth-audio.service # Servicio Bluetooth audio
│   └── storybot-nginx.conf  # Configuración Nginx proxy
├── tests/                   # Suite de pruebas
│   ├── conftest.py
│   ├── test_basic.py
│   ├── test_api/            # Tests de endpoints
│   │   ├── test_nfc.py
│   │   ├── test_stories.py
│   │   └── test_system.py
│   └── test_services/       # Tests de servicios
│       ├── test_audio.py
│       ├── test_config.py
│       ├── test_hardware_manager.py
│       ├── test_led.py
│       ├── test_nfc.py
│       ├── test_story_manager.py
│       └── test_tts.py
├── docs/                    # Documentación
│   ├── plan_robot_cuentacuentos.md
│   └── guia_profesoras_robot_cuentacuentos.docx
├── pyproject.toml
├── uv.lock
└── CLAUDE.md
```

## Licencia

MIT License - ver archivo LICENSE

## Presupuesto

Ver documento `docs/plan_robot_cuentacuentos.md` para el presupuesto completo de hardware.
