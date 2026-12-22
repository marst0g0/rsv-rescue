# rsv-rescue

**Reconstruye MP4 reproducibles a partir de archivos `.RSV` de Sony y de MP4 que nunca se cerraron.**

[![tests](https://github.com/marst0g0/rsv-rescue/actions/workflows/tests.yml/badge.svg)](https://github.com/marst0g0/rsv-rescue/actions/workflows/tests.yml)

[Read in English](README.md)

¿Se acabó la batería, salió la tarjeta o se congeló la cámara mientras grababas? Puede que te haya quedado
un archivo `.RSV`, o un `.MP4` que ningún reproductor abre (`moov atom not found`). Muchas veces el video
sigue ahí. Lo que falta es el índice que indica dónde está cada cuadro.

rsv-rescue escribe un índice nuevo usando como modelo un clip sano de la misma cámara.

- **Sin pérdida de calidad.** Copia los bytes de video y audio; nunca recodifica.
- **Tu original está a salvo.** El archivo dañado solo se abre para lectura.
- **No hay que instalar nada** aparte de Python 3.9 o posterior. Es un solo archivo y funciona sin internet.

## Antes de empezar

1. **Deja de usar la tarjeta.** No grabes en ella ni la formatees.
2. **Copia el archivo dañado** a un computador y trabaja sobre la copia.
3. **Busca un clip sano de referencia** de la misma cámara, con el mismo códec, resolución, cuadros por
   segundo, profundidad de color y ajustes de audio. Si no tienes, graba ahora unos segundos con esos
   ajustes, **en otra tarjeta**. Lo ideal es un clip de la misma sesión: mira
   [Cómo elegir la referencia](#cómo-elegir-la-referencia).
4. **Revisa el espacio libre.** El archivo rescatado pesa casi lo mismo que el dañado.

## Uso

Descarga [`rsv_rescue.py`](rsv_rescue.py) y abre una terminal en su carpeta. En Windows quizá tengas que
escribir `py` en vez de `python3`.

```sh
# 1. Ver qué contiene el archivo dañado
python3 rsv_rescue.py inspect danado.RSV

# 2. Rescatar los primeros 10 segundos y mirarlos
python3 rsv_rescue.py repair danado.RSV --reference sano.MP4 --seconds 10 -o prueba.MP4

# 3. Si la prueba se ve bien, rescatar todo
python3 rsv_rescue.py repair danado.RSV --reference sano.MP4 -o rescatado.MP4

# 4. Comparar el resultado con el original
python3 rsv_rescue.py verify danado.RSV rescatado.MP4
```

`verify` comprueba que los bytes de video y audio coinciden y que el índice apunta a cuadros reales. Para
comprobar también que todo se decodifica, usa [ffmpeg](https://ffmpeg.org). Si no muestra nada, no hubo
errores:

```sh
ffmpeg -v error -i rescatado.MP4 -map 0:v -map '0:a?' -f null -
```

**Mira el resultado antes de borrar cualquier cosa o formatear la tarjeta.**

## Cómo elegir la referencia

La cámara puede alternar entre varios grupos de ajustes de decodificación mientras graba, y un clip sano
puede incluir solo algunos. Si a la referencia le falta uno, los cuadros que lo necesitan no se verán,
aunque sus datos estén intactos.

`repair` lo revisa antes de escribir. Si falta algo, se detiene e indica qué parte del video está afectada.
Prueba con otros clips sanos, empezando por los grabados justo antes o después del dañado. Con `--dry-run`
puedes comparar clips sin escribir nada. Si ninguno sirve, `--allow-missing-settings` rescata el resto.

## ¿Perdiste los últimos segundos?

La cámara escribe por bloques, así que el final del archivo 4K quizá nunca llegó a la tarjeta. Si grabaste
proxies, busca en la carpeta `SUB`: el proxy puede durar más. Rescátalo usando un **proxy** sano como
referencia y exporta solo la parte que le falta al archivo principal:

```sh
python3 rsv_rescue.py repair SUB/danadoS03.RSV --reference SUB/sanoS03.MP4 -o proxy.MP4

# 1097.096 es la duración, en segundos, del archivo principal rescatado
ffmpeg -ss 1097.096 -i proxy.MP4 -map 0:v -map '0:a?' -c:v libx265 -crf 14 -tag:v hvc1 -c:a aac final.MP4
```

Ese final tiene calidad de proxy y sí se recodifica. En uno de nuestros archivos salvó 12 segundos.

## Qué se ha probado

| Material | Resultado |
| --- | --- |
| Sony A7S III, 4K 23.976p, HEVC 4:2:2 10 bits, LPCM de 2 canales | Tres grabaciones reales rescatadas (38:35, 18:17 y 8:14) |
| Proxies de Sony A7S III, 1080p HEVC 10 bits, audio AAC | Dos grabaciones reales rescatadas; ver la nota sobre AAC |
| H.264 (XAVC S) | Solo pruebas sintéticas |
| Otras cámaras, cuadros por segundo y cantidad de canales | Sin probar |

Solo hemos rescatado archivos reales en macOS. Las pruebas sintéticas también pasan en Windows y Linux. Si
lo usas con otra cámara, cuéntanos cómo te fue.

## Límites

- **No recupera lo que nunca se escribió.** No restaura archivos borrados, no lee tarjetas formateadas ni
  repara datos sobrescritos.
- **Se detiene en el primer bloque dañado.** Si hay daño en medio del archivo, lo que sigue queda fuera; el
  programa avisa cuando es mucho.
- **El audio de los proxies puede tener algunos clics.** El tamaño de los cuadros AAC se pierde con el índice
  y hay que estimarlo. Frente a un resultado de referencia, coincidió más del 99,9 % de los cuadros. El
  audio LPCM, el de los archivos principales que probamos, no tiene este problema.
- **Solo admite grabaciones Sony XAVC con metadatos `rtmd`.** No admite MXF.
- **No reconstruye los datos XML del clip.** Los metadatos `rtmd` de cada cuadro se conservan.

## Problemas comunes

| Mensaje o síntoma | Qué intentar |
| --- | --- |
| `no Sony rtmd packets found` | El archivo es de otro tipo o su comienzo está dañado |
| `no complete video frames found` | Usa una referencia grabada con exactamente los mismos ajustes |
| `frames need decoder settings (PPS …)` | Usa otro clip sano; mira [Cómo elegir la referencia](#cómo-elegir-la-referencia) |
| Imagen verde, gris o rota | La referencia no corresponde; prueba con otro clip |
| `metadata packets are … bytes here and … in the reference` | Puede ser inofensivo. Haz la prueba de 10 segundos |
| `not enough space` | Usa `-o` para escribir en otro disco |
| Quedaron muchos datos fuera | Puede haber daño en medio, o la referencia no corresponde |

## Cómo funciona

En [docs/format.md](docs/format.md) (en inglés) están la estructura de estos archivos y el método paso a paso.

Para ejecutar las pruebas: `python3 -m unittest discover -s tests`. Crean sus propias grabaciones diminutas.

## Otras herramientas

Si esta no te sirve, prueba [untrunc](https://github.com/anthwlock/untrunc), una herramienta general para
reparar MP4, o [repair-rsv](https://github.com/macmixing/repair-rsv), una aplicación para macOS y Windows.

## Colaborar

Consulta [CONTRIBUTING.md](CONTRIBUTING.md). Para contar un resultado, abre un issue con el modelo de tu cámara, los ajustes de grabación y lo que muestra `inspect`. **No subas
material privado.** Los clips de Sony pueden contener el número de serie de la cámara y la fecha de grabación.

## Licencia

[MIT](LICENSE). Se entrega sin garantía: conserva siempre tus archivos originales.

Este es un proyecto independiente, sin afiliación con Sony ni respaldo de su parte.
