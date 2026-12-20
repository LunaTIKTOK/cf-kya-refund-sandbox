//! A synthetic recovery state machine. No provider, authority, credentials or I/O.

#[derive(Clone, Copy)]
pub enum Reservation {
    None,
    Reserved,
    Rejected,
}

#[derive(Clone, Copy)]
pub enum Lookup {
    NotRead,
    Found,
    Missing,
    Unavailable,
}

#[derive(Debug, PartialEq, Eq)]
pub enum Step {
    ReturnReceipt,
    ReturnRejection,
    Lookup,
    Reconcile,
    HoldLookup,
    HoldUnknown,
    HoldReserved,
    RecheckApproval,
}

pub fn recovery_step(
    receipt: bool,
    unknown: bool,
    reservation: Reservation,
    lookup: Lookup,
) -> Step {
    use Step::*;
    if receipt {
        return ReturnReceipt;
    }
    if !unknown && matches!(reservation, Reservation::Rejected) {
        return ReturnRejection;
    }
    match lookup {
        crate::Lookup::NotRead => Lookup,
        crate::Lookup::Found => Reconcile,
        crate::Lookup::Unavailable => HoldLookup,
        crate::Lookup::Missing if unknown => HoldUnknown,
        crate::Lookup::Missing if matches!(reservation, Reservation::Reserved) => HoldReserved,
        crate::Lookup::Missing => RecheckApproval,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn missing_does_not_make_an_uncertain_attempt_safe_to_resend() {
        assert_eq!(
            recovery_step(false, true, Reservation::Reserved, Lookup::Missing),
            Step::HoldUnknown
        );
    }

    #[test]
    fn a_known_effect_remains_reconcilable() {
        assert_eq!(
            recovery_step(false, true, Reservation::Reserved, Lookup::Found),
            Step::Reconcile
        );
    }

    #[test]
    fn a_missing_result_needs_fresh_authority_even_without_prior_effect() {
        assert_eq!(
            recovery_step(false, false, Reservation::None, Lookup::Missing),
            Step::RecheckApproval
        );
    }

    #[test]
    fn unanswered_lookup_is_not_evidence_of_absence() {
        assert_eq!(
            recovery_step(false, false, Reservation::None, Lookup::Unavailable),
            Step::HoldLookup
        );
    }
}
