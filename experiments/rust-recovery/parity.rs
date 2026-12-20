mod recovery;
use recovery::{recovery_step, Lookup, Reservation};

fn main() {
    for receipt in [false, true] {
        for unknown in [false, true] {
            for reservation in [
                Reservation::None,
                Reservation::Reserved,
                Reservation::Rejected,
            ] {
                for lookup in [
                    Lookup::NotRead,
                    Lookup::Found,
                    Lookup::Missing,
                    Lookup::Unavailable,
                ] {
                    println!("{:?}", recovery_step(receipt, unknown, reservation, lookup));
                }
            }
        }
    }
}
