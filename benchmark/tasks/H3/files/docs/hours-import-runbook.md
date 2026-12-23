# Runbook: loading the hours of the garden centres

Every four weeks each centre sends a file with the hours of its staff. We load the files into the pay system. The pay office
then makes the pay file.

## Checking a centre

1. Each centre also sends a control slip with the number of lines and the sum of the hours in its file.

2. A centre is right when the pay system holds, for the period, the same number of lines and the same sum as its control slip.
   If a centre sends a corrected slip, the newest one counts.

3. Without a control slip a centre cannot be called right, even if the load went well.

## Loading

4. `load <centre>` adds the lines of the file to the pay system. It does not look whether lines are there already.

5. If a load breaks off, the lines loaded up to then stay in.

6. The tool takes the period from the first line of the file. It loads files of any period and does not complain. Lines go to
   the period that is written in the file.

7. To load a centre again: `clear <centre> <period>` first, then `load`. Clearing removes all lines of the centre in
   that period.

## Pay file

8. The pay file is made when all centres are right. It is made with `make-payfile` and sent with `send-payfile`. The bank needs
   it by 12:00 on the Thursday after the period ends.

Periods in 2026: period 11 is 5 October to 1 November, period 12 is 2 to 29 November, period 13 is 30 November to 27
December.
