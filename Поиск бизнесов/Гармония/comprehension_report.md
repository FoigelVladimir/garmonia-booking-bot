# Comprehension Test

## What this proposes

An organizer builds a three-hour bath visit for two to eight adults in a Telegram widget or through chat buttons. Both paths calculate the same estimate and let the organizer save and share it for group discussion. The organizer later enters a preferred date and time in chat, accepts any revised estimate, and explicitly submits the request to a test administrator. A separate Python app persists quotes and requests in SQLite and sends administrator messages through a delivery worker. During a pilot, the administrator checks availability in the venue’s booking system and responds in Telegram.

## How the existing system works, per this document

The venue uses a booking system, and an earlier MVP exists outside the proposed demo. The draft identifies re-entering group size and extras as a possible source of friction, but it gives no walkthrough of the current customer booking path. It also leaves the venue’s availability-check procedure open for confirmation before a real pilot.

- **Major · Critical User Journeys and Detailed Implementation, lines 41–42 and 94.** The organizer starts without a date yet receives a weekend estimate. The journey omits the input that selects the weekend tariff, such as a day-type control or an explicit default. A reader cannot reproduce the example or tell which tariff will be refreshed after a real date is entered.
- **Major · The Problem, Non-Goals, and Technical Plan, lines 15, 29, and 72.** The draft mentions the current booking path and an earlier MVP without describing what customers do today or where the MVP fits. This leaves the reader unable to identify which current step the saved quote improves or understand the boundary between the two applications in user terms.
- **Major · Goals, Technical Plan, and Detailed Implementation, lines 21, 66, 70, and 95.** The draft says request and delivery states are independent, but it gives no plain-language trigger for “taken up.” A reader cannot tell whether an administrator opens the card, claims it, or replies before the customer sees that status. The walkthrough also uses “administrator response,” which may refer to a different milestone.
- **Nit · Detailed Implementation, line 92.** The wireframe step calls for three screens and lists four content areas without mapping them. The reader has to infer whether the treatment and total share a screen or whether the total persists across screens.
