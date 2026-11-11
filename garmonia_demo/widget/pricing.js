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
  const extraFee = Math.max(0, guests - terms.included) * terms.extra;
  const treatmentFee = recipients * terms.treatment[treatment];
  const lines = [
    terms.base[profile],
    extraFee,
    terms.tub[tub],
    treatmentFee,
  ];
  const tot = lines.reduce((sum, amount) => sum + amount, 0);
  return {lines, tot, pp: Math.ceil(tot / (100 * guests)),
          rem: tot - terms.advance, reasons: []};
}
