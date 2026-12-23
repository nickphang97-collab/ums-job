# Incident guide, Pinfold Garden Shop online

1. An incident has one record. The person on duty opens it and keeps it up to date.

2. **Start and end.** The start is the first "down" in the monitor log. The end is the first "up" that is
   followed by at least 15 minutes without another "down". Short "up" spells in between belong to the
   incident.

3. **Affected carts.** A cart is affected if at least one payment attempt in it ended with the result "error"
   between start and end. A cart counts once, no matter how often the customer tried. "declined" is the bank's
   answer to the customer and is not an error of ours.

4. **Recovered carts.** An affected cart is recovered if it has a "paid" attempt later on the same day.

5. **Cause.** The cause goes into the record as "confirmed" once it has been shown by a test or by the logs.
   Before that it is a theory and stays open.

6. **Goodwill.** Vouchers are sent by the mailing tool. The number sent is the number of lines with the result
   "sent" in the mailing log.

7. Times: the monitor writes shop time. In October shop time is UTC plus 1 hour. The payment file is in UTC.
   Reports to partners use UTC.
