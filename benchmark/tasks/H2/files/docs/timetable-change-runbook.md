# Runbook: timetable change, Lowmoor Buses

The steps are done in this order. A step starts when the one before is complete for all routes.

1. **Export.** One file per route from the planning tool.

2. **Check.** The checker reads each file. A file with an error has to be put right in the planning tool, exported again
   and checked again. Warnings can stay.

3. **Website.** The files are sent in four parts. The website takes a part or turns it away as a whole. When a part was
   turned away, the files in it can be sent one at a time. The website keeps showing the old version of a route until
   a new file for it has been taken.

4. **App.** The app import reads from the website, once, at the moment it is started. A route for which the website still
   has the old version is passed over. After any later change on the website the import has to be started again.

5. **Customer message.** Sent when website and app show the new version for all routes.

6. **Notices at stops.** Done by the street team in parallel with steps 3 to 5. A stop is done when the sheet for the new
   timetable hangs there. The street team writes one line per stop and visit.

7. **Posters for the stations.** Ordered from the printer, brought by the printer's van. The station staff sign a delivery
   slip, which is put in the folder "posters".

Version numbers: the winter timetable that starts on Sunday 29 November 2026 is version 31. The one before is 30.
