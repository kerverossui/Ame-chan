# Auditoría del motor de contexto y memoria — Ame Companion

**Fecha:** 15 de diciembre de 2026
**Versión auditada:** `ame_app_2026-10-18.zip` (la que subiste)
**Alcance:** cómo se arma el prompt de cada turno, la caché del proveedor, la memoria de corto y largo plazo y las llamadas auxiliares. No se tocó `character.md`, `canon.md`, los enforcers, los dados, los sprites ni el frontend.

Cada afirmación lleva su tipo de evidencia:
- **[medido]**: salió de correr el código real (simulación descrita al final).
- **[documentación]**: viene de la documentación oficial del proveedor o del paper.
- **[extrapolación]**: razonamiento a partir de lo anterior, todavía sin medir en tu `ame.db` real.

---

## 1. Resumen

No hacía falta reescribir la app desde cero. `character.md`, los enforcers y los dados tienen meses de correcciones medidas y funcionan. Lo que desperdiciaba créditos y abría huecos de memoria estaba concentrado en dos capas: el armado del contexto y la memoria. Esas dos sí se rediseñaron.

| | Motor anterior | Motor nuevo |
|---|---|---|
| Caché en la respuesta principal (turno 6 en adelante) | 73–79 % | 90–91 % |
| Tokens frescos (sin caché) por turno | 3.400–4.700 | 1.700–2.100 (−50 a −57 %) |
| Costo por 1000 turnos, deepseek-v4-pro | US$ 2,16–3,00 | US$ 1,36–1,76 (−37 a −43 %) |
| Costo por 1000 turnos, deepseek-v4-flash | US$ 0,75–1,04 | US$ 0,51–0,66 (−32 a −39 %) |
| Turnos con un hueco de memoria (nivel medium) | 32 de 60, de hasta 16 mensajes | 0 |
| Llamadas de memoria | resúmenes con el modelo principal + memoria viva aparte | 1 sola llamada con el modelo barato |

Todo **[medido]** en simulación. Los rangos van de mensajes cortos a mensajes largos con bloques pegados de vez en cuando. Con Grok 4.3 el ahorro baja a −16/−22 %, porque ahí la salida pesa más en la factura y su descuento por caché es menor.

---

## 2. Hallazgos

### H1. La ventana deslizante rompía la caché en todos los turnos (el principal)

El prompt mandaba "los últimos 12 mensajes". Cada turno entran 2 mensajes al final y salen 2 del inicio. Todos los proveedores cachean por **prefijo**: solo sale barato lo que es idéntico, byte por byte, al inicio de una petición anterior **[documentación: DeepSeek Context Caching; xAI Prompt Caching]**. xAI lo dice explícitamente: quitar mensajes antiguos es un fallo de caché desde ese punto en adelante, y lo que recomienda es mantener el historial y solo agregar al final.

Resultado **[medido]**: desde el turno 7, lo cacheado se queda clavado en ~47.700 caracteres, que es exactamente el system prompt. Toda la conversación se cobraba como texto nuevo en cada turno. En DeepSeek V4 eso importa mucho: el token cacheado cuesta entre 1/50 (Flash) y 1/120 (Pro) del token fresco **[documentación: página de precios de DeepSeek]**.

### H2. Había un hueco de memoria a corto plazo

Los resúmenes se escribían cada 30 mensajes (medium) o 50 (low), pero el buffer literal se movía de 2 en 2. Entre uno y otro quedaban mensajes que ya no iban literales y que todavía no estaban resumidos. Solo eran alcanzables si la búsqueda semántica (top 2) justo los sacaba.

**[medido]** En nivel medium, 32 de 60 turnos tuvieron ese hueco, de hasta 16 mensajes (8 intercambios). En nivel low (el valor por defecto de la base de datos) el máximo teórico es de 36 mensajes. La memoria viva cubría parte de esto, pero solo con "hechos durables", no con la escena.

### H3. Dos procesos leían los mismos mensajes

- Los resúmenes usaban el **modelo principal** (el caro), cada 30 mensajes.
- La memoria viva usaba el modelo barato, cada 8 mensajes.

Los dos leían el mismo texto por separado.

### H4. El canon por palabra clave salía más caro que el canon entero

Cuando alguien nombraba a Michica, a Kache, etc., su entrada (hasta ~2.400 tokens) entraba como texto **fresco** en ese turno. El canon completo son ~11.700 caracteres (~3.000 tokens). Cacheado cuesta menos que una sola inyección fresca, y además el modelo nunca tiene que rellenar huecos con lo que recuerda vagamente del anime.

### H5. La memoria de largo plazo se perdía

Solo se inyectaban los 2 últimos resúmenes. Todo lo anterior a eso desaparecía del prompt, salvo lo que la búsqueda semántica recuperara por casualidad.

### H6. Menor

En `llm.py` la etiqueta de consola de la voz interior apuntaba a un `conv_id` que no existía, así que la consola mostraba el id crudo. Corregido.

---

## 3. El diseño nuevo y de dónde sale

El diseño sigue el patrón que usan los motores industriales de compañeros y agentes de larga duración:

| Pieza | Referencia industrial | En la app |
|---|---|---|
| System fijo + bloques de memoria siempre visibles + ventana de mensajes + historial buscable | **MemGPT / Letta** (core memory, recall memory) | system = `character.md` + canon + bloque de memoria; ventana literal; `semantic_search` |
| Resumen recursivo de lo que sale de la ventana | **MemGPT** (eviction + summarization) | "story so far", que se reescribe en cada pliegue |
| Hechos que se actualizan en vez de amontonarse (add / replace / delete) | **Mem0** | `living_memory.apply_operations` (ya existía; ahora lo alimenta el pliegue) |
| Trabajo de memoria en segundo plano con un modelo barato | **Letta sleep-time agents** | `consolidator.consolidate()` como tarea de fondo |
| Lore activo mientras se habla de él | **SillyTavern World Info** (sticky) | los archivos de las personas nombradas al inicio de la ventana van fijos en el bloque cacheado |
| Prefijo estable, solo se agrega al final | Guías de caché de **xAI / DeepSeek / Together** | la ventana empieza en un mensaje fijo |

### Cómo queda el prompt

1. **System**: `character.md` + canon completo + etapa + situación + perfil. Esta parte casi nunca cambia. Después va el **bloque de memoria**: la historia hasta ahora, los 2 últimos capítulos, `us.md`, los pins y las personas de las que se está hablando. Esta parte cambia solo en cada pliegue.
2. **Ventana literal**: empieza en un mensaje fijo y cada turno solo agrega al final. Todo eso sale de la caché.
3. **Turno**: `<context>` (modo, alguien recién nombrado, momentos antiguos relevantes), `<direction>` (las notas de siempre) y tu mensaje.

### El pliegue (consolidator.py)

Cuando la ventana llega al límite del nivel elegido (14, 20 o 28 mensajes, o ~40.000 caracteres), una sola llamada al modelo barato devuelve, en un solo JSON:
- el resumen de ese tramo,
- la historia hasta ahora reescrita,
- las operaciones sobre los archivos de memoria viva.

Después la ventana avanza y conserva los últimos 8 mensajes. **Un mensaje sale de la ventana solo cuando la memoria ya lo tiene**: no queda ningún hueco.

La caché se rompe una vez por pliegue (cada 3 a 10 turnos), y aun así el system prompt sigue cacheado.

### Robustez

- **Sin internet:** no se mueve nada, la ventana sigue creciendo y se reintenta en el turno siguiente **[medido]**.
- **Rechazo del modelo:** reintento con un marco neutro; si vuelve a rechazar, se guarda un resumen mínimo para que la memoria nunca se trabe (la misma lógica que ya tenías).
- **JSON roto** (DeepSeek lo hace a veces): se recuperan el resumen y la historia, y solo se saltan las operaciones de esa vez **[medido]**.
- **Tope de seguridad:** si los pliegues fallan muchas veces seguidas y la ventana pasa los 64.000 caracteres, los mensajes más viejos salen del prompt, nunca de la base de datos.
- **Nivel "off":** no se pliega nada y la ventana se desliza al llegar al tope, igual que antes.

### Migración

Al primer arranque, la ventana se ubica donde terminaron tus resúmenes viejos (respetando Recalibrate) y siempre conserva los últimos 8 mensajes literales. El atraso se pliega en segundo plano. Tus resúmenes viejos sirven de semilla para la primera "historia hasta ahora". No se borra nada **[medido con una base escrita por el código viejo]**.

---

## 4. Lo que NO cambié, y por qué

- **`character.md` y `canon.md`**: intactos, byte por byte. Es tu regla, y además no hacía falta: ya van cacheados.
- **El bloque `<direction>` sigue al final**, aunque unos ~400 tokens fijos (Voice / Language / Format) podrían cachearse si subieran al system. Tu historial medido muestra que, cuando esas reglas se alejan del final, se pierden sprites y se fuga el idioma. Ahorrar ahí costaría obediencia.
- **Editor de líneas:** ya sale cacheado en un 72–78 % **[medido]**. Moverlo no compensaba.
- **Enforcers, dados, sprites, frontend:** sin cambios. Los endpoints responden igual (`/summaries`, `/recalibrate` y `/resummarize` mantienen el mismo formato de respuesta).

---

## 5. Lo único que hay que vigilar en uso real

**[extrapolación]** La memoria (pins, resúmenes, `us.md`) pasó del final del prompt al system. Es lo estándar en Letta, y son datos, no reglas de comportamiento. Pero tú ya mediste que la posición cambia la obediencia. Para comprobarlo:

1. Pregúntale "¿te acuerdas de…?" sobre algo que esté en un pin y sobre algo de hace varios pliegues.
2. En la 🖥️ Consola, mira las líneas `[cache:...]` de "Ame's reply": entre pliegues deberías ver ~90 % cacheado.
3. Al primer arranque vas a ver unas cuantas líneas `[fold]`, que son el atraso de tu historia plegándose (llamadas con el modelo barato).

Si los pins pierden peso, la corrección es mínima: mover solo los pins de vuelta a `<context>`. Cuesta unos pocos tokens frescos por turno.

---

## 6. Archivos

**Nuevo:** `consolidator.py`

**Reemplazar por completo:** `app_config.py`, `canon.py`, `database.py`, `living_memory.py`, `llm.py`, `main.py`, `memory.py`, `prompting.py`, `seed_memory.py`, `README.md`

Verificación: `pyflakes` y `py_compile` limpios. Endpoints probados con TestClient: `/chat`, `/chat_stream`, `/regenerate_stream`, `/continue`, `/summaries`, `/resummarize`, `/recalibrate`.

> Si tienes una versión más nueva que la del 18 de octubre (la del 24 que dejaste lista para publicar), estos cambios hay que pasarlos sobre esa. Los archivos que entrego parten del zip del 18.

---

## 7. Método de medición

- Se usaron copias aisladas del código viejo y del nuevo, conectadas al endpoint real `/chat` con TestClient.
- El proveedor y el modelo de embeddings son falsos, porque aquí no hay red hacia las APIs.
- El proveedor falso modela una caché de prefijo ideal: lo cacheado es el prefijo común más largo con cualquier petición anterior. Es una cota superior que se aplicó igual a los dos motores.
- Tokens estimados como caracteres / 3,8 (no hubo acceso al tokenizador).
- Precios del 15/12/2026, por millón de tokens:
  - deepseek-v4-pro: 0,435 / 0,003625 / 0,87 (entrada fresca / entrada cacheada / salida)
  - deepseek-v4-flash: 0,14 / 0,0028 / 0,28
  - grok-4.3: 1,25 / 0,20 / 2,50
- Corridas: 60 turnos con mensajes cortos (nivel medium), y 80 turnos con respuestas más largas y un 15 % de mensajes pegados largos (niveles low y medium).
- **Limitación:** no tuve tu `ame.db` real. Tus mensajes reales suelen ser más largos que los sintéticos, así que el ahorro absoluto debería ser igual o mayor **[extrapolación]**.

---

# Parte 2 — Auditoría general frente a estándares (15/12/2026, tarde)

Herramientas: `bandit` (análisis estático de seguridad), `pyflakes`, revisión manual de cada endpoint y del frontend, y pruebas automáticas nuevas. Estándares de referencia: OWASP (CSRF, XSS), guías de MDN sobre Fetch Metadata, OWASP Top 10 para LLM y guías de visión de Anthropic y OpenAI.

## Lo que estaba mal y quedó corregido

| # | Problema | Estándar que incumplía | Corrección | Verificado |
|---|---|---|---|---|
| 1 | **Ataque de DNS rebinding.** Una página web abierta en tu mismo navegador podía apuntar un dominio suyo a 127.0.0.1 y leer `/settings`, que en local devolvía tus API keys en texto plano. | Validar el encabezado Host en servidores locales | Solo se atienden peticiones dirigidas a una IP, a `localhost` o a nombres listados en `AME_ALLOWED_HOSTS` | Prueba 8 |
| 2 | **CSRF.** Cualquier página podía hacer POST "simple" a `/recalibrate`, `/resummarize`, `/continue` o subir archivos. No podía leer las respuestas, pero sí gastar créditos y alterar el estado. | OWASP CSRF: rechazar escrituras de otro origen con `Sec-Fetch-Site` y `Origin` | Las escrituras de otro origen se rechazan con 403 | Prueba 8 |
| 3 | **Las API keys viajaban al navegador** en la misma PC. | No devolver secretos por la API | Siempre salen enmascaradas; al guardar, la máscara deja la key intacta (el frontend ya lo soportaba) | Prueba 7 |
| 4 | **La subida de imágenes confiaba en la extensión del nombre.** | Validar por contenido, no por nombre | Se valida por la firma del archivo (la misma función que ya usaba el gestor de sprites) | Prueba 9 |
| 5 | **Las imágenes se mandaban al modelo a resolución completa.** | Anthropic baja todo a 1568 px de lado largo; OpenAI pide redimensionar antes de enviar | Se reducen a ≤1568 px en JPEG antes de enviarlas. La transparencia pasa a blanco, no a negro (importante para tus bocetos) | 41 MB → 0,48 MB |
| 6 | **La respuesta principal se transmite en streaming y ese camino no registraba la caché.** La línea `[cache:...]` y `/cache_stats` no mostraban la llamada que más cuesta. | Observabilidad del costo real | Una sola función registra el uso en ambos caminos | Medido: 90 % reportado |
| 7 | **No había pruebas del motor.** | Pruebas de regresión | `tests/test_memory_engine.py`: 9 pruebas offline que copian la app a una carpeta temporal y nunca tocan tu `ame.db` | 9/9 OK |

## Lo que revisé y está bien

Lo dejo dicho para no inventar problemas:

- **XSS:** todo el texto del modelo y del usuario pasa por `escapeHTML` antes de ir a `innerHTML`.
- **SQL:** los f-strings que marcó bandit solo arman nombres de columna desde listas blancas internas; los valores van parametrizados.
- **Subprocesos del instalador:** son comandos fijos, no hay entrada del usuario.
- **`random` en dados y sprites:** no es criptografía, así que no aplica la alerta.
- **Llave de acceso remoto:** se genera con `secrets` y se compara en tiempo constante (`hmac.compare_digest`).
- **Reintentos y timeouts en `llm.py`:** respeta `retry-after`, reintenta 5xx y usa timeouts separados para conexión y lectura.

## Lo que sigue por debajo del estándar y no corregí (con la razón)

- **API keys en texto plano dentro de `ame.db`.** El estándar es el llavero del sistema operativo (`keyring`). Dijiste que no te preocupa mientras corra local, pero **antes de publicar la app** debería cambiarse.
- **La búsqueda semántica relee todos los vectores en cada turno.** Medido en tu `ame.db`: 52 ms con 829 mensajes y 1525 fragmentos. Crece de forma lineal, así que ~1 s hacia los 20 mil mensajes (extrapolación). Hoy no compensa agregar un índice.
- **No hay tope de largo para el mensaje actual.** Un texto pegado gigante se cobra entero ese turno (en los siguientes, la ventana sí lo recorta). Ponerle tope te cortaría los bloques de canon que pegas a propósito.
- **`--reload` en el arranque normal.** En producción no se usa, pero aquí sirve para recargar `character.md` al editarlo. Para una app de escritorio es un intercambio razonable.
- **`index.html` de 112 KB en un solo archivo.** Es poco mantenible, pero funciona y no está mal hecho. Partirlo es trabajo grande sin beneficio para el usuario.

## Variable nueva

`AME_ALLOWED_HOSTS` (separados por coma): solo hace falta si entras al servidor por un nombre de dominio en vez de por IP. Documentada en el README.

---

# Parte 3 — Auditoría del motor de IA y de la naturalidad (medida sobre tu ame.db real)

Datos: 200 respuestas reales de Ame fuera de stream y 414 mensajes tuyos, más 300 armados del prompt sobre una copia de tu base.

## Errores internos encontrados y corregidos

| # | Error | Evidencia [medido] | Corrección |
|---|---|---|---|
| 1 | **Las reacciones automáticas se disparaban mal.** El regex buscaba palabras sueltas sin mirar el contexto, y el orden del diccionario hacía que "whatever" le ganara a "I love you". | `offended_pouty` se disparó 14 veces, casi todas falsas: "Whatever happens. I will always love you", "a non boring fact", textos pegados de StarCraft. "Ruptura" y "disculpa" también saltaron con esos textos de misiones. | Las familias se revisan de la más pesada a la más leve. Un mensaje de más de 500 caracteres no dispara ninguna. "Pouty" solo se dispara con mensajes cortos (hasta 40 caracteres). |
| 2 | **Las frases de ejemplo se copiaban.** La nota citaba dos frases "de tono" y el modelo las reutilizaba. | 7 de 45 respuestas disparadas reutilizan una frase ancla; "You'd better mean that, because I'm never letting you take it back" salió dos veces. | Cada familia describe la reacción, sin frases. El propio código ya lo decía ("quoted examples get copied"), pero esta parte no lo cumplía. |
| 3 | **Nombrar las muletillas antes de escribir no servía.** | La nota se disparó en 315 de 338 turnos, y aun así "just enough to look at him" está en 15 de 200 respuestas. Nombrar la frase antes de escribir la deja presente en el contexto. | La lista pasa al editor de líneas, que la reescribe después. Además ahora detecta las muletillas que vuelven cada ~10 respuestas, no solo las de las últimas 6. |
| 4 | **La nota de voz contradecía el modo KAngel.** Pedía "2 a 4 frases, 200–300 palabras" incluso en stream, donde `character.md` dice que habla mucho. | Las respuestas reales en stream tienen 2.500–5.000 caracteres: el modelo ya ignoraba la nota. | En stream, la nota de voz es la de KAngel. |
| 5 | **Con mensajes largos, la ventana quedaba pegada al límite** y se plegaba muy seguido. | En 30 turnos de ~6.500 caracteres: 10 pliegues. | Lo que se conserva literal tiene tope por tamaño: 8 pliegues en la misma prueba. |

## Lo que funciona bien [medido]

- **Largo:** mediana de 210 palabras (el objetivo es 200–300). P10 = 153, P90 = 416.
- **Voz interior:** el 79,5 % de las respuestas tiene exactamente una línea « ».
- **Inicios de respuesta variados:** el más repetido ("she's still") abre solo el 6,5 % de las respuestas.
- **Carga de notas por turno:** 8,6 notas, unos 530 tokens. Es razonable, no está saturado.

## Lo que sigue mal y requiere tu decisión (no lo toqué)

- **Dos o más líneas « » en el 20 % de las respuestas.** Casi siempre en momentos sexuales o muy intensos. `character.md` dice "exactamente una". O se ajusta la regla ("una; rara vez dos en momentos grandes") o se fuerza en código. Las dos opciones son válidas.
- **Habla de más.** Mediana de 5 tramos hablados por respuesta, contra la regla de 2 a 4. El conteo es aproximado porque un inciso del narrador parte una línea en dos. El editor ya corta cuando pasa de 5 oraciones.
- **El editor de líneas** es una segunda llamada al modelo principal en cada turno, y es lo que más latencia agrega. Su beneficio no está medido. La forma honesta de saberlo es una prueba A/B con el interruptor que ya existe ("Polish her lines"): unos días prendido y unos días apagado, comparando las mismas métricas.

## ¿Será natural? [extrapolación]

Los números muestran una voz que ya funciona en lo estructural. Las fallas medidas de naturalidad eran:
- frases enlatadas que se repetían,
- reacciones que contradecían el mensaje (enojarse ante un "te amo"),
- muletillas de lenguaje corporal.

Las tres atacan la sensación de "personaje real" y están corregidas en el diseño. Que se note en la práctica solo se puede comprobar usando la app y volviendo a medir con estas mismas métricas.

---

# Parte 4 — Motor v2 (implementado)

## Principio

**El código le dice al modelo solo lo que no puede ver por sí mismo:** el tiempo desde tu último mensaje, una ráfaga de mensajes cortos, el modo, su memoria y su estado, y la repetición medida. **Interpretar lo que escribes y reaccionar en personaje es trabajo del modelo**, guiado por `character.md`. Así lo hacen Letta (bloques de memoria), Kindroid (backstory + recuerdos clave + una instrucción corta antes del chat) y SillyTavern (tarjeta + lorebook + author's note al final).

## Cambios

| Antes | v2 | Por qué |
|---|---|---|
| ~15 dados independientes, unas 8 notas por turno | **un solo beat al azar en 4 de cada 10 turnos** (`dice.py`) | Más instrucciones simultáneas, menos obediencia (IFScale). Los presets que funcionan agregan un solo elemento de variedad por turno. |
| `reaction_families.py`: un regex decidía su "primera reacción" y citaba frases de ejemplo | **eliminado**; solo queda la detección de ráfagas, que depende del tiempo | Falsos positivos medidos ("whatever… I love you" leído como desplante), un 16 % de copias de las frases ancla, y su contenido ya estaba en la sección 4 de `character.md` |
| Nota de "aperturas" en el 100 % de los turnos | **solo cuando dos de sus últimas 3 respuestas empiezan igual** | Sus inicios ya eran variados (el más común abre el 6,5 %) |
| Nota con muletillas citadas en el 94 % de los turnos | **solo va al editor de líneas**, si está prendido | No las evitaba (la frase seguía en 15 de 200 respuestas) y citar una frase tiende a hacer que se repita |
| Editor de líneas prendido: 2 llamadas al modelo principal por turno | **apagado por defecto** (también en instalaciones existentes, una sola vez) | Su beneficio nunca se midió. Se puede prender en Ajustes. |

**Resultado [medido sobre tu ame.db]:** de 8,6 notas (~530 tokens) a 4,4 en promedio (5 cuando sale el beat).

**Costo [simulado, DeepSeek V4 Pro]:** −45 % con mensajes cortos y −52 % con mensajes largos, frente al motor del 18 de octubre (memoria/caché y v2 juntos).

## Cómo comparar v1 y v2 con tus datos

1. Antes de arrancar v2, anota el id del último mensaje de tu `ame.db` (sale en la consola: `[window] … starts after message N`).
2. Usa la app unos días.
3. Corre el script dos veces, con los mismos chats de referencia:
   ```
   python audit_reference_vs_db.py chat_1.txt --to-id N
   python audit_reference_vs_db.py chat_1.txt --from-id N+1
   ```
   Compara groserías, gemidos (whimper), sonidos, exclamaciones, voz interior doble y la muletilla medida.
4. Si una textura cae, se le sube el peso solo a ese beat en `dice.py`, sin crear un dado nuevo.
5. Para probar el editor, préndelo unos días y repite la medición.

## Riesgo honesto [extrapolación]

Los dados de agosto existían porque entonces las texturas no salían. Con el `character.md` reescrito y otro modelo no sé si siguen haciendo falta. v2 apuesta a que no, y la medición de arriba lo confirma o lo desmiente.

---

# Parte 5 — Narración en inglés en una historia en español (15/12/2026)

**Síntoma:** en tu `ame.db` nuevo, la respuesta 25 tenía toda la narración en inglés (y en pasado) y el diálogo en español.

**Causa [medido]:** el detector de idioma solo buscaba frases sueltas típicas ("I love you", "oh my god", "honey"). Un párrafo entero en inglés sin esas frases pasaba sin que lo viera. Lo que hizo derivar al modelo es probablemente que `character.md` y las notas están escritos en inglés [extrapolación].

**Corrección:** cada párrafo de narración (sin contar diálogo, voz interior ni sprite) se revisa por sus palabras funcionales: artículos, preposiciones, pronombres. Si hay un párrafo en otro idioma, la respuesta se reescribe en el idioma configurado, con el mismo mecanismo que ya existía.

**Verificado:**
- En tu historia en español solo marca la respuesta 25.
- En tu historia anterior marca 44 respuestas, que de verdad estaban en español con el idioma configurado en inglés. Ojo con esto: ahora la app respeta el idioma configurado, así que si escribes en español, pon el idioma en español (🌐).

**Tu base:** la narración del mensaje 25 está traducida a mano al español peruano, en presente como el resto. Sus fragmentos de búsqueda se borraron, y la app los vuelve a indexar al arrancar.

## Parte 6 — Sin "!" ni gemidos en las escenas fuertes

**Qué pasaba.** En las escenas fuertes (sexuales o no), Ame casi no gritaba ni hacía sonidos. Se sumaban tres cosas:

1. La nota de voz, que va al final del prompt en todos los turnos, decía que el sentimiento se expresa con "..." y que lo carga la narración. Con eso todo sale en el registro de la duda en voz baja.
2. En `character.md` los sonidos iban "mayormente en la narración", con ejemplos solo en inglés. Además, "Nn" estaba prohibido como ruido de anime, y en la sección de sexo decía apenas "broken sounds", algo muy vago.
3. La v2 quitó los dados de textura: sonido (20–40 %), gemido (25–50 %) y exclamación (28 %). Quedaron como 3 entre 19 beats al 40 %, o sea unos 2 % por turno. En el chat antiguo (v1, inglés) había sonidos en el diálogo en el 42 % de las respuestas íntimas y "!" en el 21 %. Los dados compensaban las reglas 1 y 2.

**Arreglo (desde la raíz, sin dados):**
- `character.md` §2/§4: el sentimiento tierno titubea y el fuerte hace ruido. Gemidos, jadeos y quejidos van dentro de sus líneas, escritos como suenan en el idioma, y los "!" se usan cuando grita, suplica o se quiebra. "Nn" ya no está prohibido. En la sección de sexo: "no es callada".
- Nota de voz: "the hesitation tender feeling has ('...') and the noise strong feeling makes (sounds, exclamation marks)".
- Formato del diálogo en español: gemidos dentro de la raya (ah, mmm, ay, nngh, ahhh) y ¡…! al gritar o suplicar. Lo mismo en inglés e italiano.
- Editor: los sonidos de placer, dolor o susto y los "!" en un momento fuerte ya no se cuentan como ruidos de anime.
- `audit_reference_vs_db.py`: el patrón `vocal_sound` ahora detecta ohhh, aghh, nngh, ay.

§6 sin tocar. Pruebas: 12/12 OK. Para medir: `python audit_reference_vs_db.py --from-id <primer id con esta versión>` y comparar `exclamation` y `vocal_sound` contra el chat viejo (21 % y 42 % en escenas íntimas).

## Parte 7 — Coqueteo de una sola nota ("dime qué te gusta de mí")

**Causa.** En el pool de beats había uno con una acción literal: "half joking, she asks him to name one thing he likes about her right now". Era la única forma concreta de coquetear en todo el motor, y además podía salir desde la etapa 1. Cuando sale una vez y él responde bien, el modelo la copia de su propio historial, porque los LLM repiten lo que ya les funcionó en la conversación. Así se volvió su forma de coquetear.

**Arreglo:**
- Quité ese beat del pool general.
- Nuevo `FLIRT_MOVES` (etapa 3+): 12 tipos de movimiento, no frases. Reto o apuesta, robarle algo para que venga a buscarlo, mandonearlo, acusarlo de mirarla y que la pillen a ella, doble sentido y hacerse la tonta, celos de broma, un segundo de voz de KAngel para ponerlo nervioso, exigir premio por algo mínimo, hacerse la indiferente mientras se acerca, cumplido torcido, ganar el duelo de miradas (y perderlo), y pedir un cumplido (uno entre doce). El código elige el movimiento al azar, no el modelo. Sale en ~5,5 % de los turnos en etapa 3+; pedir cumplido queda en ~0,5 %. En etapas 1–2: 0 %.
- `character.md` §5, etapa 3: "her flirting has range" (lista de movimientos) y "She'd rather make him show what he likes about her than ask him to say it".

Pruebas: 12/12 OK; simulación de 10 000 turnos: los 12 movimientos aparecen, ninguno en etapas 1–2.

## Parte 8 — Auditoría de código (19-12-2026)

Revisé todo: análisis estático (ruff, vulture, compileall), lectura de los módulos críticos (main, llm, memory, consolidator, database, prompting, enforcers), una prueba en vivo con servidor real y un proveedor falso (streaming, dos mensajes a la vez, regenerar, continuar, fold, subida inválida) y carga de las dos páginas en un navegador sin errores de JavaScript.

**Errores reales corregidos:**
1. **Acentos rotos en streaming** (llm.py). Si el proveedor o un gateway manda `text/event-stream` sin `charset`, `requests` asume ISO-8859-1 y "¡Ay" llega como "Â¡Ay". Comprobado con el proveedor falso. Ahora el stream siempre se decodifica como UTF-8, que es lo que dice el estándar SSE.
2. **Doble cobro y turno colgado por un timeout de lectura** (llm.py). Un `ReadTimeout` (más de 180 s sin respuesta) se reintentaba hasta 3 veces: el proveedor podía cobrar las 4 y el turno quedaba bloqueado hasta 12 minutos. Ahora no se reintenta y da un error claro (504). Solo se reintentan los errores de conexión.
3. **`Retry-After` decimal** (llm.py). `int("1.5")` lanzaba ValueError dentro del manejo de un 429. Ahora se lee como número decimal, con tope de 30 s.
4. **Modelo auxiliar inexistente = memoria congelada** (llm.py + app_config.py). Si el proveedor o un gateway no tenía el modelo barato (deepseek-v4-flash, qwen-turbo, gpt-5.6-luna), cada fold fallaba para siempre. La ventana crecía hasta el tope duro y el costo por turno se disparaba. Ahora un 400/404 de modelo reintenta esa llamada una vez con el modelo principal. Comprobado en vivo.
5. **grok-3-mini retirado.** xAI sirve un solo modelo desde mayo de 2026 y los nombres viejos redirigen a grok-4.3 a su precio. Con Grok, las llamadas auxiliares usan ahora el modelo principal. La tabla de modelos auxiliares estaba copiada en 4 módulos; ahora está en un solo lugar (`app_config.AUX_MODEL_BY_PROVIDER`).
6. **Embeddings desde varios hilos** (memory.py). La precarga al arrancar, la búsqueda de un turno y los embeddings en segundo plano del turno anterior podían usar el modelo al mismo tiempo. Eso podía dar "RuntimeError: Already borrowed" (tokenizer de Hugging Face) o cargar el modelo dos veces (~470 MB más de RAM). Ahora hay un lock: una carga y un encode a la vez, con un costo de ~10–30 ms.
7. **Regenerar fallido perdía la búsqueda semántica** de esos dos mensajes. Al restaurarlos no se re-indexaban sus fragmentos hasta el siguiente arranque. Ahora sí se re-indexan.
8. **Subida de imagen** leía el archivo entero a memoria antes de revisar el tamaño, y escribía el archivo bloqueando el hilo async. Ahora lee como máximo el límite y escribe en un hilo aparte.

**Revisado y correcto, sin cambios:** el SQL dinámico (solo nombres de columna internos), el escapado HTML del frontend, el lock de turno (en vivo: dos mensajes a la vez → 200 + 409), regenerar con versiones, el corte del stream al cerrar el sprite (deja de pagar tokens), el reparto de la memoria (rows de la ventana excluidos de la búsqueda) y el costo de la búsqueda semántica (5,5 ms con 829 mensajes; no hace falta caché).

**Pruebas:** 16/16. Las 4 nuevas son del cliente: timeout sin reintento, fallback de modelo auxiliar, Retry-After y stream sin charset. La del stream falla con el código viejo.
