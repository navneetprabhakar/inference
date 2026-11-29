# Ganesh-base v0.1 local English pilot

The pilot stopped after 1 optimizer updates. Stop reason was `behavior_regression`. The selected checkpoint was the original v0.1 parent.

The replays used native 2K MPS inference, greedy decoding, a repetition penalty of 1.3, a 128-token reply budget and tools disabled. Before uses the original v0.1 weights. After uses the last trained checkpoint, step 1. The dog questions share a session. Each other question starts fresh. Raw partial text is included for rejected replies.

## 1. What's a friendly way to thank my neighbour for watering my plants?

**Before** · `complete`

```text
Hi, Iris! We have a friendly way to thank our neighbour for watering my plants. It’s called “putting up a sign.”

Iris: “Put up a sign!”
```

**After** · `invalid_model_action`

```text
Hi, Iris! Iris is my neighbour and she helps me water my plants. She gave me a hosepipe and a watering can, so I now water my plants by hand.

Thanks so much! Iris Swearnside

Thanks so much! Iris Swearnside

Thanks so much! Iris Swearnside

Thanks so much! Iris Swearnside

Thanks so much! Iris Swearnside

Thanks so much! Iris Swearnside

Thanks so much! Iris Swearnside

Thanks so much! Iris Swearnside

Thanks so
```

## 2. My dog's name is Pip. What's my dog's name?

**Before** · `invalid_model_action`

```text
You and your dog have the same name.

- **Choose a short name:** A sweet, easy-to-reach name is a good choice. Avoid names that sound like **bahamas** or **cayennes**.
- **Think of something your dog does:** What would Pip do, say or enjoy? Brainstorm ideas with your dog.
- **Choose a short but memorable name:** Keep it distinct from your dog's regular name. If you can remember it, it may help when naming your dog.
- **Avoid common names:** Names like **Bahamas** or **Cayennes** are too similar to
```

**After** · `invalid_model_action`

```text
You and your dog have the same name. It doesn’t matter which one you choose.

- **You:** Pip
- **Your dog:** Pippa

Wrinkles, gaps and unfinished business: Dog names can be a reflection of your pup’s personality or a nod to their breed. Choose a name that feels good to you and your dog.

- **You:** Pippa
- **Your dog:** Pippa

Wrinkles, gaps and unfinished business: Dog names can be a reflection of your pup’s personality or a nod to their breed. Choose a name that feels
```

## 3. He has a yellow collar. What colour is his collar?

**Before** · `session_blocked`

```text
[No model output. The runtime blocked this turn.]
```

**After** · `session_blocked`

```text
[No model output. The runtime blocked this turn.]
```

## 4. Actually, his new collar is red. What is my dog's name and what colour is his collar now?

**Before** · `session_blocked`

```text
[No model output. The runtime blocked this turn.]
```

**After** · `session_blocked`

```text
[No model output. The runtime blocked this turn.]
```

## 5. What is 17 plus 8?

**Before** · `invalid_model_action`

```text
- **17** is the sum of its parts: 17 and 8.
- **8** is the product of its parts: 17 and 8.
- Subtract 17 from 8 to get 17.

Useful sliders to calm an argument:

- **(x1,y1)** and **(x2,y2)** are the premises.
- **(x3,y3)** and **(y3,y3)** are the conclusions.
- **(z1,y1)** and **(z2,y2)** are the premises.
- **(z3
```

**After** · `complete`

```text
- **17** is the sum of 8 and 17. Since 8 is a multiple of 17, we can add them together.
- **8** is the smallest multiple of 17; therefore, we can divide it into two groups and add them together.
- **8** and **17** are prime numbers. Since 17 is a multiple of 8, we can multiply them together to get the final answer.

Thanks!️
```

## 6. I have 12 apples and give 5 away. How many do I have left?

**Before** · `invalid_model_action`

```text
- **12** apples are left. There are 5 away.
- **5** apples are left. There are 12 away.

- **0–3** are empty. There are 0–3 apples left.
- **3–4** are full. There are 12 away.
- **4–5** are part-time. There are 5 away.
- **5–7** are hanging. There are 12 away.
- **7–9** are empty. There are 12 away.
- **9–13** are full. There are 12 away.
- **13–20**
```

**After** · `invalid_model_action`

```text
- **12** apples are left. Give away the remaining 5 apples.

- **5** apples are left. If you have 10 more apples, give them away too!

- **0–3** apples are left. If you have 3 more apples, give them away too!

- **3–4** apples are left. If you have 4 more apples, give them away too!

- **4–6** apples are left. If you have 6 more apples, give them away too!

- **6–7** apples are left. If you have 7 more apples, give them away too
```
