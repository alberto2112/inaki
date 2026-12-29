# Tool Config Protocol — `config/tool_config.yaml`

Credenciales y ajustes de las tools (hoy, las de extensiones) viven en su **propio
fichero**, `config/tool_config.yaml`, bajo una raíz `tool_config:` con un
namespace por tool.

Este fichero es **del daemon**: el store lo lee al arrancar y lo reescribe en
cada `configure`. Se mantiene **separado de `global.yaml`** — ese es del operador
(`providers.*`, tokens), y este protocolo no lo toca nunca. **No participa del
merge de 2 capas.**

**El usuario puede configurar tools desde cualquier canal hablándole al agente**
— la tool expone `operation=configure` y persiste acá vía el protocolo
(`IToolConfigStore`). Editar el YAML a mano también funciona, pero el store lo lee
solo al arrancar y cada `configure` reescribe el bloque desde memoria: después de
editarlo, reiniciá el daemon (`inaki reload`) antes de volver a configurar.

```yaml
tool_config:
  web_search:
    api_key: "enc:gAAAA..."     # cifrada en reposo (Fernet, clave en ~/.inaki/secret.key)
    search_depth: basic         # los campos no sensibles quedan en plano
    max_results: 5
  mi_tool:
    username: usuario
    password: "enc:gAAAA..."
    base_url: https://api.example.com
    timezone: Europe/Madrid
```

## Cómo funciona

Una tool declara `config_namespace` (class attr) y el registro le inyecta el store al
instanciarla (`instantiate_tool`, llamado desde `inaki/app/extensions.py`). Las escrituras de `configure` tienen efecto inmediato (sin
reinicio) y sobreviven reinicios.

Los campos sensibles se cifran en reposo con la clave autogenerada en
`<home>/secret.key` (por defecto `~/.inaki/secret.key`, 0600) y `show_config` los
muestra enmascarados.

> **Honestidad sobre el modelo de amenaza:** clave y datos comparten disco. El
> cifrado protege contra una divulgación accidental del YAML, no contra un
> atacante con acceso al filesystem.

**Respaldá `secret.key`**: si se pierde, los valores cifrados son irrecuperables
(la tool simplemente te va a pedir que la configures de nuevo).

Sin credenciales la tool igual se registra; el LLM recibe un error
`CONFIGURATION REQUIRED` que le indica preguntarle al usuario y llamar a
`configure` — esa es la UX conversacional del protocolo.

Ninguna tool builtin lo consume: lo usan las extensiones que declaran
`config_namespace` (`web_search`, `ideogram`, `treblo`…), a las que el registro
les inyecta el store por constructor (`config_store`).

> **NUNCA** crees un YAML de config propio por tool: el store compartido por
> namespace ya existe. → `tool-config-protocol` en [`migraciones.md`](migraciones.md)
