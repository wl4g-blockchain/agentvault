/** Unit-test resolution only; production browser acceptance loads the official remote. */
export default function UnavailableRemote() {
  throw new Error('AuthGuard remote is unavailable in this unit test')
}
