# Wishlist

Queue of features and fixes:

- a new feature of fix goes into todo
- from there it either goes to [design](#design) and [DESIGN.md](/DESIGN.md) is
  updated
- after implemented, it moves from [design](#design) to [done](#done)
- if rejected during design or implementation, it goes to [rejected](#rejected)

## todo

- [ ] option for `nvidia-cuda-mps-control -d`
- [ ] option for `OMP_NUM_THREADS`; possible other flags too

## design

## done

- [x] create (and keep updated?) a SKILL that ships with `mco`
- [x] we need some color in our lives
- [x] remove `Cleaning` from all (human?) ouputs.
- [x] `Failed`, `Aborted` and `Done` should not be displayed while their value
      is 0. The moment one row has a non-zero value at that column the column can
      be displayed.
- [x] I think I like the format `dec26`, `nov23` better.
- [x] allow multiple `grid_*.yaml` files in the same experiment. The result
      is then the cartezian product of each summed over all config files.

## rejected
