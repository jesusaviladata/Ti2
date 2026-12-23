# Data Express Agent 0.5.8

- Fecha de preparación: 23 de diciembre de 2026
- Base: 0.5.7

## Espacio en disco

- **El agente reporta todos los discos locales del servidor desde que se instala.** Antes solo medía los discos de las conexiones de backup, y un servidor usado únicamente para Limpieza no aparecía en Almacenamiento.
- No incluye unidades de CD, USB ni letras de red. Los destinos de backup por red se siguen midiendo.
- Al agregar o cambiar una conexión de backup, el reporte se actualiza sin reiniciar el servicio.

## Al actualizar

No hace falta volver a vincular el servidor ni validar la raíz otra vez. Actualice cuando no haya una simulación, una limpieza ni un backup en curso, porque el servicio se reinicia.
