Feature: User authentication
  Background:
    Given a registered technical user with a generated password

  Scenario: Password login and scheduled password rotation
    When the user signs in with their current password
    Then they receive a JWT that grants access to their profile
    When the user changes their password from their authenticated session
    Then the earlier JWT is rejected
    And the old password is rejected
    When the user signs in with their current password
    Then they receive a JWT that grants access to their profile

  Scenario: Email confirmation is required after enabling two-factor authentication
    Given the user has confirmed email two-factor authentication
    When the user signs in with their current password
    Then the API returns a challenge without a JWT
    And the challenge cannot authorize a profile request
    When the user submits a wrong email code
    Then the API rejects the code
    When the user submits the code delivered to their mailbox
    Then they receive a JWT that grants access to their profile
    And the same code cannot be used again

  Scenario: A challenge stops accepting codes after five failures
    Given the user has confirmed email two-factor authentication
    When the user signs in with their current password
    And the user submits a wrong email code 5 times
    Then the API rejects the correct email code too

  Scenario: A temporary lock limits password attempts and allows recovery
    When the user submits a wrong password 4 times
    And the user signs in with their current password
    Then they receive a JWT that grants access to their profile
    When the user submits a wrong password 5 times
    Then even the correct password is rejected
    When the temporary lock expires
    Then they receive a JWT that grants access to their profile
