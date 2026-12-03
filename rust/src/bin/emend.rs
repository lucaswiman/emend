fn main() {
    let code = emend_core::cli::run_cli();
    if code != 0 {
        std::process::exit(code);
    }
}
