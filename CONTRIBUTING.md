# Contributing

Issues and pull requests are welcome in English or Spanish.
Se aceptan issues y pull requests en inglés o español.

## Reports

Results from other cameras and recording modes are the most useful contribution, including the ones that
work. Use the recovery report template. Never upload private footage: Sony clips can contain the camera's
serial number and the recording date.

## Code

- Keep `rsv_rescue.py` a single file that needs only the Python standard library (3.9 or later).
- Never open the damaged file for writing.
- Stop with a clear message instead of guessing silently.
- Do not copy code from GPL projects such as untrunc; this project uses the MIT license.
- Add a synthetic test for each change in behaviour. Do not commit footage.
- Update both `README.md` and `README.es.md`, and add a line to `CHANGELOG.md`.

Run the tests with:

```sh
python3 -m unittest discover -s tests
```
