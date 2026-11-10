function calculatePrice(terms, selection) {
  const [profile, guests, tub, treatment, recipients] = selection;
  if (selection.length !== 5 || !selection.every(Number.isInteger) ||
      profile < 0 || profile >= terms.base.length ||
      guests < terms.minGuests || guests > terms.maxGuests ||
      tub < 0 || tub >= terms.tub.length ||
      treatment < 0 || treatment >= terms.treatment.length ||
      recipients < 0 || recipients > guests ||
      (treatment === 0) !== (recipients === 0)) {
    throw new RangeError('Selection is outside the demo catalog');
  }
  const lines = [
    terms.base[profile],
    guests > terms.included ? null : 0,
    terms.tub[tub],
    recipients > 1 ? null : terms.treatment[treatment],
  ];
  const reasons = ['', 'extra_guests', '', 'treatment'].filter((_, i) => lines[i] === null);
  if (reasons.length) return {lines, tot: null, pp: null, rem: null, reasons};
  const tot = lines.reduce((sum, amount) => sum + amount, 0);
  return {lines, tot, pp: Math.ceil(tot / (100 * guests)),
          rem: tot - terms.advance, reasons: []};
}
