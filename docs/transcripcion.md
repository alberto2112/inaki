# `transcription` — transcripción de voz

Habilita la transcripción de mensajes de voz, audio y `video_note` que llegan por
cualquier canal (Telegram, gateway). Se define en `config/global.yaml` (sobreescribible
por agente, campo a campo) y se activa con `enabled: true`: está apagada por defecto,
porque manda el audio a un servicio externo.

```yaml
transcription:
  enabled: true                        # default false: hay que pedirla
  provider: "groq"                     # referencia a providers.groq
  model: "whisper-large-v3-turbo"
  language: "es"                       # ISO-639-1; null = autodetectar
  timeout_seconds: 60
  max_audio_mb: 25                     # audios más grandes se rechazan sin llamar al provider
```

## Providers disponibles

Auto-descubiertos desde `inaki/perception/adapters/transcription/` vía la constante
`PROVIDER_NAME` a nivel de módulo — sin registro manual.

| `provider` | `base_url` por defecto | `model` típico |
|------------|------------------------|----------------|
| `groq`     | `https://api.groq.com/openai/v1` | `whisper-large-v3-turbo` |
| `openai`   | `https://api.openai.com/v1`      | `whisper-1` |

Ambos hablan el mismo dialecto `/audio/transcriptions` de OpenAI (Groq clonó su
API), así que un único adapter base (`BaseTranscriptionProvider`) sirve para los
dos — cada provider concreto solo declara su `base_url` por defecto y su
etiqueta. Para usar OpenAI:

```yaml
transcription:
  provider: "openai"                   # referencia a providers.openai
  model: "whisper-1"
```

> **El registry de transcripción es independiente de los de LLM y embedding.** Que
> un provider esté disponible como LLM (p. ej. `openrouter`, `deepseek`) NO lo
> hace disponible para transcripción — acá solo viven los servicios que exponen
> de verdad la API de audio (hoy: `groq`, `openai`). OpenRouter, por ejemplo,
> solo rutea `/chat/completions` y no tiene endpoint de transcripción.

Las credenciales (`api_key`, `base_url`) NO van en este bloque — se resuelven
desde `providers.<provider>` en el registry (p. ej. `providers.groq`).

## Encenderla o apagarla por agente

El global puede declarar el provider una vez y cada agente decidir con `enabled` en su
`config.yaml` (el resto del bloque se hereda):

```yaml
transcription:
  enabled: true    # este agente transcribe con el provider del global
```

Sin `enabled: true` (o sin bloque en ninguno de los dos niveles) el agente no
transcribe: ni transcripción ni turno. El audio deja rastro igual (persistencia
simétrica): en Telegram se persisten el file_id y un bloque de attachment; en el
gateway se guarda la nota de voz y la app recibe el aviso `voz_deshabilitada`.

## Flujo del handler de voz

Los pasos siguientes son los de Telegram. También aplican a documentos con mime
`audio/*` — un mp3 adjuntado "como fichero" entra por acá. En grupos, las reacciones
y respuestas de error solo se envían si el mensaje dispara turno.

1. Compuerta de identidad: en privado, usuario vinculado y habilitado para el agente; en grupos, chat permitido. Si no pasa, el audio no se transcribe ni se guarda (en privado, a quien no está vinculado se le responde "No te conozco…").
2. `file_id` persistido en `telegram_files.db` SIEMPRE (antes de cualquier chequeo de feature).
3. El agente transcribe (`transcription.enabled: true`) — si no, se
   persiste el bloque `@audio` en historial (sin turno) y se corta.
4. Tamaño ≤ `max_audio_mb` — si no, bloque `@audio` + reacción 👎 + respuesta.
5. Reacción 👀, transcripción → turno cuyo mensaje de usuario es el bloque de
   attachment `@audio ... at <local_path>` + `@transcription: <texto>` (de ahí en
   adelante, el mismo pipeline que un mensaje de texto). Una transcripción fallida
   o vacía también deja el bloque `@audio`.

Un `video_note` sigue el mismo flujo, con un bloque `@video` en lugar de `@audio`.

En el gateway, la nota de voz se guarda, se transcribe y dispara un turno con el
bloque `@audio`. Si no se puede transcribir, el bloque queda en el historial sin
turno y la app recibe un aviso (`audio_demasiado_grande` o `transcripcion_fallida`).

## Errores de arranque comunes

Solo se comprueban en los agentes con `transcription.enabled: true`, y abortan el
arranque con un `ConfigError` que nombra al agente:

- Falta la entrada `providers.<provider>` referenciada por `transcription.provider`,
  o su `api_key`.
- El provider no tiene adapter de transcripción.

> ⚠ **Privacidad:** el audio se manda al provider externo configurado en
> `transcription.provider` (Groq u OpenAI). Para contenido sensible dejá
> `transcription.enabled` en `false` (el default) en ese agente, o esperá a que haya un provider local. El
> fichero de audio SÍ queda guardado en disco, en
> `<workspace>/telegram/<file_unique_id>.<ext>` (Telegram) o bajo
> `<workspace>/gateway/` (gateway), para que el LLM pueda operar sobre él por su
> path local; el texto transcrito queda en el historial (`history.db`) y puede
> alimentar la memoria.
