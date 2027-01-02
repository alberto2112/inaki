# `workspace` — contención de paths para las file tools

Cada agente puede declarar un `workspace` que controla a qué paths pueden
acceder las tools de fichero. Se configura en `agents/main/<id>/config.yaml`
(o en `config/global.yaml`, como base para todos):

```yaml
workspace:
  path: "/srv/inaki/workspaces/mi-agente"  # Directorio raíz permitido
  containment: "strict"                    # strict | warn | off
```

## Modos de contención

| Modo | Comportamiento |
|------|----------------|
| `strict` | Bloquea cualquier path fuera de `workspace.path`. La tool devuelve un error al LLM. **Default.** |
| `warn` | Permite paths fuera del workspace pero loguea un WARNING. Útil para depurar. |
| `off` | Sin restricciones. La tool accede a cualquier path del sistema. |

## Tools afectadas

| Tool | ¿Sandboxed? |
|------|-------------|
| `read_file` | ✅ sí |
| `write_file` | ✅ sí |
| `patch_file` | ✅ sí |
| `edit_file` | ✅ sí |
| `send_file`, `send_to_telegram` | ✅ sí — el fichero que envían pasa por el mismo guard |
| `send_artifact` | ✅ sí — siempre `strict`, sea cual sea `workspace.containment` |
| `delegate` (`input_files`) | ✅ sí — siempre `strict` |
| `knowledge_admin` (`ingest`) | ❌ no — copia el fichero indicado al índice sin comprobar el workspace; solo lo puede pedir el operador |
| `shell_exec` | ❌ no — ejecuta comandos sin restricción de paths |
| `scheduler`, resto de builtins | ❌ no aplica |

> ⚠ `shell_exec` no es una tool builtin, sino una extensión (`ext/`), y no tiene
> contención de ningún tipo. Si el LLM puede llamar a `shell_exec`, puede operar
> sobre cualquier path al que llegue el proceso.

## Sub-agentes

Un sub-agente no hereda este alcance. Cada delegación tiene su propio directorio,
`<workspace.path del que delega>/dwss/<8 caracteres>`, y sus cuatro tools de fichero no
salen de él: siempre `strict`, sea cual sea la `containment` del que delega. Los paths
relativos salen de ese directorio.

Con `delegate(grant_parent_workspace=true)` esas tools alcanzan además el workspace del que
delega, con su misma `containment` y nunca más que él.

No es un sandbox completo: `shell_exec` y las demás extensiones no están encerradas, y las
tools que envían ficheros siguen resolviendo contra el workspace del que delega.

## Notas

Si `workspace.path` no está definido en ninguna capa, el default es
`~/inaki-workspace`. Para evitar ambigüedades en producción (systemd),
especificá siempre un path absoluto.

`workspace.containment` no se puede cambiar en runtime con la tool `config`.
